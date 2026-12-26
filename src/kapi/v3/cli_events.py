"""Provider-specific CLI event normalization. Only designated records carry usage."""

from __future__ import annotations

import json
import math
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable


_MAX_SAFE_TOKEN_INT = 10**15
_MAX_SAFE_COST_USD = 10**12


def is_oversized_pos_token_num(v: Any) -> bool:
    """Return True when ``v`` is an oversized integer or overflowing scientific-notation JSON float > _MAX_SAFE_TOKEN_INT."""
    return (type(v) is int and v > _MAX_SAFE_TOKEN_INT) or (
        type(v) is float and ((math.isfinite(v) and v > _MAX_SAFE_TOKEN_INT) or (math.isinf(v) and v > 0))
    )


def safe_nonneg_token_int(v: Any) -> tuple[bool, int]:
    """Return ``(is_valid, clamped_nonneg_int)`` without float overflow on arbitrarily large JSON ints or scientific floats."""
    if is_oversized_pos_token_num(v):
        return False, _MAX_SAFE_TOKEN_INT
    if type(v) is not int or v < 0:
        return False, 0
    return True, int(v)


def safe_nonneg_cost_usd(v: Any) -> tuple[bool, float]:
    """Return ``(is_valid, clamped_nonneg_usd)`` without OverflowError on arbitrarily large JSON ints."""
    if type(v) is int:
        if v < 0:
            return False, 0.0
        if v > _MAX_SAFE_COST_USD:
            return False, float(_MAX_SAFE_COST_USD)
        return True, float(v)
    if type(v) is float:
        if not math.isfinite(v) or v < 0.0:
            return False, 0.0
        if v > _MAX_SAFE_COST_USD:
            return False, float(_MAX_SAFE_COST_USD)
        return True, v
    return False, 0.0


_HTTP_FAILURE_STATUS_CODES: frozenset[int] = frozenset(
    {401, 402, 403, 408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529}
)

_LOCAL_OS_PERMISSION_RE = re.compile(
    r"\bpermissionerror\b"
    r"|\[errno\s+\d+\]"
    r"|\berrno\s+(?:1|13)\b"
    r"|\b(?:eacces|eperm)\b"
    r"|\boperation\s+not\s+permitted\b"
    r"|\bread-only\s+file\s*system\b"
    r"|\bpermission\s+denied\s*:\s*['\"/._~a-z0-9-]"
    r"|(?:['\"][^\n'\"]*[/\\][^\n'\"]*['\"]|(?<![/\w.'\"-])(?:/|\.{1,2}/)[^\s'\":]+|(?<![a-z0-9_.-])[a-z0-9_.-]+/[a-z0-9_./-]+)\s*:\s*permission\s+denied\b"
    r"|\b(?:bash|sh|zsh|python\d*|cat|cp|mv|rm|mkdir|touch|chmod|chown|git|open)\b[^\n]{0,120}\bpermission\s+denied\b",
    re.IGNORECASE,
)

_ASSERTION_FAILURE_RE = re.compile(
    r"\bAssertionError\s*:[^\n]*",
    re.IGNORECASE,
)

_HTTP_STATUS_PREFIX_PAT = (
    r"(?:\bhttp(?:/\d(?:\.\d)?)?(?:\s+(?:status(?:\s+code)?|error))?\s*[:=]?\s*"
    r"|\b(?:http[_\s-]+)?status[_\s-]+code\s*[:=]\s*"
    r"|\bstatus\s*[:=]\s*"
    r"|\berror[_\s-]+code\s*[:=]\s*)"
)

_PROVIDER_FAILURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "auth_required",
        re.compile(
            rf"{_HTTP_STATUS_PREFIX_PAT}401\b(?!\s*(?:!=|==|<=|>=|<|>))"
            r"|(?:^|[\s:(\[{\"'])401\s+(?:unauthorized|unauthenticated|authentication|auth\b|api[_\s-]*key|invalid|client\s+error)"
            r"|\b(?:unauthorized|unauthenticated)\b"
            r"|\bauthentication\s+(?:failed|error|required|failure|denied|missing|expired)\b"
            r"|\b(?:invalid|missing|expired|incorrect|revoked|bad|no|empty|malformed)[_\s-]+(?:api[_\s-]*key|credentials?|bearer[_\s-]+token|access[_\s-]+token|auth[_\s-]+token)\b"
            r"|\b(?:api[_\s-]*key|credentials?)\s+(?:is\s+|are\s+|was\s+)?(?:missing|invalid|required|expired|not\s+set|not\s+found|not\s+configured|rejected)\b"
            r"|\b(?:not\s+logged\s+in|login\s+required|sign[\s-]+in\s+required|re-?authenticate)\b"
            r"|\bplease\s+(?:log\s*in|sign\s+in|authenticate|run\s+[^\n]{1,40}\blogin\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "permission_denied",
        re.compile(
            rf"{_HTTP_STATUS_PREFIX_PAT}403\b(?!\s*(?:!=|==|<=|>=|<|>))"
            r"|(?:^|[\s:(\[{\"'])403\s+(?:forbidden|access\s+denied|permission\s+denied|client\s+error)"
            r"|(?:^|\b(?:http|status|error)\b[^\n]{0,24}):\s+403\s*$"
            r"|\bforbidden\b"
            r"|\b(?:api\s+|account\s+|organization\s+|model\s+|access\s+)?permission\s+denied\b"
            r"|\binsufficient[_\s-]+permissions?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "quota_or_rate_limit",
        re.compile(
            rf"{_HTTP_STATUS_PREFIX_PAT}(?:402|429)\b(?!\s*(?:!=|==|<=|>=|<|>))"
            r"|(?:^|[\s:(\[{\"'])429\s+(?:too\s+many\s+requests|quota|rate|resource[_\s-]+exhausted|limit|client\s+error)"
            r"|(?:^|[\s:(\[{\"'])402\s+(?:payment\s+required|billing|quota|credits?|insufficient|client\s+error)"
            r"|\b(?:too\s+many\s+requests|rate[_\s-]*limit(?:ed|s|ing|_exceeded|_error)?|ratelimit(?:ed)?|insufficient_quota|resource_exhausted|billing_hard_limit_reached|payment\s+required)\b"
            r"|\bbilling[_\s-]+(?:error|not[_\s-]+active|disabled|required|hard[_\s-]+limit)\b"
            r"|\binsufficient[_\s-]+(?:funds|balance)\b"
            r"|\b(?:insufficient|exceeded|exhausted|over|out\s+of|no\s+remaining|reached)[_\s-]+(?:your\s+|the\s+|current\s+|api\s+|account\s+|daily\s+|monthly\s+|usage\s+)*(?:quota|credits?|credit\s+balance)\b"
            r"|\b(?:quota|credits?|credit\s+balance)\s+(?:is\s+|has\s+been\s+|was\s+)?(?:exceeded|exhausted|depleted|reached|too\s+low|insufficient|limit(?:\s+reached|\s+exceeded)?)\b"
            r"|\b(?:hit|reached|exceeded|exhausted|over)[_\s-]+(?:your\s+|the\s+|current\s+|api\s+|account\s+|organization\s+|org\s+|team\s+|workspace\s+|plan\s+|subscription\s+|tier\s+|daily\s+|weekly\s+|monthly\s+|hourly\s+|session\s+)*(?:usage|spending|spend|billing|plan)\s+limits?\b"
            r"|\b(?:usage|spending|spend|billing|plan)\s+limits?\s+(?:is\s+|has\s+been\s+|was\s+)?(?:hit|reached|exceeded|exhausted)\b"
            r"|\busage[_\s-]+limit[_\s-]+(?:reached|exceeded|exhausted|error)\b"
            r"|^\s*quota\s*$",
            re.IGNORECASE,
        ),
    ),
    (
        "model_unavailable",
        re.compile(
            r"\b(?:unknown|unsupported|unrecognized|invalid)\s+model\b"
            r"|\bmodel\s+(?:not\s+found|is\s+not\s+supported|is\s+unavailable|unavailable)\b"
            r"|\bmodel_not_found\b"
            r"|\bdoes\s+not\s+exist\s+or\s+you\s+do\s+not\s+have\s+access\b",
            re.IGNORECASE,
        ),
    ),
    (
        "provider_unavailable",
        re.compile(
            rf"{_HTTP_STATUS_PREFIX_PAT}(?:408|500|502|503|504|520|521|522|523|524|529)\b(?!\s*(?:!=|==|<=|>=|<|>))"
            r"|(?:^|[\s:(\[{\"'])(?:500\s+internal\s+server\s+error|502\s+bad\s+gateway|503\s+(?:service\s+)?unavailable|504\s+gateway\s+time[\s-]*out|529\s+(?:server\s+|api\s+)?overloaded)\b"
            r"|\b(?:internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+time[\s-]*out|server\s+(?:is\s+)?overloaded|api\s+overloaded|overloaded_error|upstream\s+(?:connect\s+error|unavailable|timeout|timed\s+out))\b"
            r"|\b(?:api_connection_error|apiconnectionerror|connection\s+refused|connection\s+reset(?:\s+by\s+peer)?|connection\s+timed\s+out|network\s+is\s+unreachable|no\s+route\s+to\s+host|econnrefused|econnreset|etimedout|enetunreach|ehostunreach|eai_again)\b"
            r"|\b(?:temporary\s+failure\s+in\s+name\s+resolution|name\s+or\s+service\s+not\s+known|nodename\s+nor\s+servname\s+provided|getaddrinfo\s+(?:failed|enotfound))\b"
            r"|\b(?:tls\s+(?:handshake|certificate|error|alert|eof)|ssl(?:_error|\s+certificate|\s+handshake|:\s*certificate_verify_failed)|certificate\s+verify\s+failed)\b",
            re.IGNORECASE,
        ),
    ),
)


_CANONICAL_PROVIDER_FAILURE_CODES: frozenset[str] = frozenset(
    reason for reason, _ in _PROVIDER_FAILURE_PATTERNS
)


def classify_provider_failure_text(raw: str) -> str:
    """Classify provider/transport outage messages into canonical failure codes."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if _ASSERTION_FAILURE_RE.search(text):
        text = _ASSERTION_FAILURE_RE.sub("", text).strip()
        if not text:
            return ""
    text_low = text.lower()
    is_local_perm = (
        (
            any(k in text_low for k in ("permissionerror", "errno", "eacces", "eperm", "read-only"))
            or ("permission" in text_low and "denied" in text_low)
            or ("operation" in text_low and "permitted" in text_low)
        )
        and bool(_LOCAL_OS_PERMISSION_RE.search(text))
    )
    for reason, pat in _PROVIDER_FAILURE_PATTERNS:
        if reason == "permission_denied" and is_local_perm:
            continue
        if pat.search(text):
            return reason
    return ""


def _coerce_http_failure_status(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val in _HTTP_FAILURE_STATUS_CODES:
        return val
    if isinstance(val, str):
        s = val.strip()
        if len(s) <= 6 and s.isascii() and s.isdigit() and int(s) in _HTTP_FAILURE_STATUS_CODES:
            return int(s)
    return None


_ASSERTION_TYPE_RE = re.compile(
    r"^(?:[\w.]+\.)?AssertionError$",
    re.IGNORECASE,
)

_HTTP_STATUS_NORM_KEYS: frozenset[str] = frozenset(
    {"status", "statuscode", "httpstatus", "httpstatuscode", "code", "errorcode"}
)
_MAX_ERROR_INSPECT_DEPTH = 16
_RECURSIVE_ERROR_SUBCONTAINER_NORM_KEYS: frozenset[str] = frozenset(
    {
        "result",
        "response",
        "httpresponse",
        "output",
        "error",
        "errors",
        "data",
        "item",
        "part",
        "message",
        "content",
        "body",
        "details",
        "detail",
        "cause",
        "reason",
        "event",
    }
)
_NESTED_ERROR_CONTAINER_NORM_KEYS: frozenset[str] = frozenset(
    {
        *_RECURSIVE_ERROR_SUBCONTAINER_NORM_KEYS,
        "type",
        "name",
    }
)
_TOP_ERROR_CONTAINER_NORM_KEYS: frozenset[str] = frozenset(
    {"httpresponse", "cause", "details", "error", "errors", "message", "detail", "reason", "body"}
)
_TERMINAL_CLI_EVENT_KINDS: frozenset[str] = frozenset(
    {"result", "complete", "done", "turn.completed", "step_finish"}
)
_CODEX_NONFATAL_CONFIG_WARNING_RE = re.compile(
    r"(?i)\A\s*(?:warning:\s*)?(?:"
    r"codex\s+is\s+ignoring\s+\d+\s+unrecognized\s+configuration\s+setting\."
    r"|`[a-z0-9_.-]+`\s+is\s+(?:deprecated(?:\s+and\s+ignored|\s+and\s+will\s+be\s+removed|\s+because|\.\s+use)|ignored\b)"
    r"|-c/--config\s+is\s+deprecated\s+for\b"
    r")"
)
_CODEX_WARNING_ALLOWED_KEYS: frozenset[str] = frozenset({"type", "message", "thread_id", "session_id", "timestamp"})


def _is_codex_nonfatal_config_warning(protocol: str, kind: str | None, event: dict[str, Any]) -> bool:
    """Return True ONLY for pure codex-cli startup config-deprecation warnings wrapped as `type: 'error'`.

    Rejects any event carrying structured error/status/result/billing fields, duplicate keys,
    provider failure signatures, or non-matching leading text so real errors always fail closed.
    """
    if protocol != "codex" or kind != "error":
        return False
    if event.get("_json_dup_conflict") or event.get("_json_dup_keys"):
        return False
    if not set(event.keys()).issubset(_CODEX_WARNING_ALLOWED_KEYS):
        return False
    for sk in ("type", "thread_id", "session_id"):
        if sk in event and not isinstance(event[sk], str):
            return False
    if "timestamp" in event:
        ts = event["timestamp"]
        if isinstance(ts, bool) or not isinstance(ts, (str, int, float)):
            return False
    if event_carries_billing_fields(event) or _record_has_http_failure_status(event):
        return False
    msg = event.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return False
    if classify_provider_failure_text(msg):
        return False
    return bool(_CODEX_NONFATAL_CONFIG_WARNING_RE.match(msg))


def _norm_err_key(raw_key: Any) -> str:
    return str(raw_key or "").replace("_", "").replace("-", "").lower()


def _dict_is_assertion_error(obj: dict[str, Any], *, allow_top_type: bool = True) -> bool:
    keys = (
        ("type", "_result_error_type", "name", "error_type", "errorType", "exception", "code")
        if allow_top_type
        else ("_result_error_type", "name", "error_type", "errorType", "exception", "code")
    )
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and _ASSERTION_TYPE_RE.fullmatch(v.strip()):
            return True
    return False


def _record_has_assertion_error(rec: dict[str, Any]) -> bool:
    if _dict_is_assertion_error(rec, allow_top_type=True):
        return True
    for k in ("error", "result", "cause", "exception", "data"):
        sub = rec.get(k)
        if isinstance(sub, dict) and _dict_is_assertion_error(sub, allow_top_type=True):
            return True
    return False


def _record_has_http_failure_status(
    rec: dict[str, Any], *, allow_recoverable_tool_items: bool = False
) -> bool:
    """Return True when a record or nested error/result envelope carries an explicit HTTP failure status code."""
    if not isinstance(rec, dict) or _record_has_assertion_error(rec):
        return False

    def _scan_list(seq: list[Any], depth: int) -> bool:
        if depth > _MAX_ERROR_INSPECT_DEPTH:
            return True
        for el in seq:
            if isinstance(el, dict) and _scan(el, depth):
                return True
            if isinstance(el, list) and _scan_list(el, depth + 1):
                return True
        return False

    def _scan(obj: Any, depth: int = 0) -> bool:
        if not isinstance(obj, dict) or _dict_is_assertion_error(obj, allow_top_type=True):
            return False
        if depth > _MAX_ERROR_INSPECT_DEPTH:
            return True
        if depth > 0 and allow_recoverable_tool_items and _is_recoverable_tool_item(obj):
            return False
        dups = obj.get("_json_dup_keys")
        for k, v in obj.items():
            if k in _INTERNAL_DUP_META_KEYS:
                continue
            nk = _norm_err_key(k)
            if nk in _HTTP_STATUS_NORM_KEYS:
                if _coerce_http_failure_status(v) is not None:
                    return True
                if isinstance(dups, dict) and isinstance(dups.get(k), list):
                    if any(_coerce_http_failure_status(dv) is not None for dv in dups[k]):
                        return True
            elif nk in _RECURSIVE_ERROR_SUBCONTAINER_NORM_KEYS:
                if isinstance(v, dict) and _scan(v, depth + 1):
                    return True
                if isinstance(v, list) and _scan_list(v, depth + 1):
                    return True
                if isinstance(dups, dict) and isinstance(dups.get(k), list):
                    for dv in dups[k]:
                        if isinstance(dv, dict) and _scan(dv, depth + 1):
                            return True
                        if isinstance(dv, list) and _scan_list(dv, depth + 1):
                            return True
        return False

    return _scan(rec, 0)


def _extract_structured_error_text(*records: Any, include_result_fields: bool = False) -> str:
    if any(isinstance(r, dict) and _record_has_assertion_error(r) for r in records):
        return ""
    parts: list[str] = []

    def _collect(val: Any, depth: int = 0, *, key_name: str = "") -> None:
        if depth > _MAX_ERROR_INSPECT_DEPTH + 1 or val is None:
            return
        norm_kn = _norm_err_key(key_name)
        if norm_kn in _HTTP_STATUS_NORM_KEYS:
            st_code = _coerce_http_failure_status(val)
            if st_code is not None:
                parts.append(f"http {st_code}")
                return
        if isinstance(val, str):
            if val.strip():
                parts.append(val.strip())
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            parts.append(str(val))
        elif isinstance(val, dict):
            if _dict_is_assertion_error(val, allow_top_type=True):
                return
            for k, sub_v in val.items():
                if k in _INTERNAL_DUP_META_KEYS:
                    continue
                nk = _norm_err_key(k)
                if nk in _HTTP_STATUS_NORM_KEYS:
                    _collect(sub_v, depth + 1, key_name=str(k))
            for k, sub_v in val.items():
                if k in _INTERNAL_DUP_META_KEYS:
                    continue
                nk = _norm_err_key(k)
                if nk not in _HTTP_STATUS_NORM_KEYS and nk in _NESTED_ERROR_CONTAINER_NORM_KEYS:
                    if nk in ("result", "response", "output", "content") and isinstance(sub_v, str):
                        continue
                    _collect(sub_v, depth + 1, key_name=str(k))
        elif isinstance(val, list):
            err_dict_items = [
                el
                for el in val
                if isinstance(el, dict)
                and inspect_error_and_status_flags(
                    el, check_nested_type=True, allow_recoverable_tool_items=False
                )[0]
            ]
            if err_dict_items:
                for item in err_dict_items:
                    _collect(item, depth + 1)
            else:
                for item in val[:8]:
                    if isinstance(item, dict) and norm_kn in ("content", "output"):
                        continue
                    _collect(item, depth + 1)

    for rec in records:
        if not isinstance(rec, dict):
            continue
        if _dict_is_assertion_error(rec, allow_top_type=True):
            continue
        for k, sub_v in rec.items():
            if k in _INTERNAL_DUP_META_KEYS:
                continue
            if _norm_err_key(k) in _HTTP_STATUS_NORM_KEYS:
                _collect(sub_v, 0, key_name=str(k))
        for k, sub_v in rec.items():
            if k in _INTERNAL_DUP_META_KEYS:
                continue
            nk = _norm_err_key(k)
            if nk in _TOP_ERROR_CONTAINER_NORM_KEYS:
                _collect(sub_v, 0, key_name=str(k))
            elif nk in _RECURSIVE_ERROR_SUBCONTAINER_NORM_KEYS and not isinstance(sub_v, str):
                _collect(sub_v, 0, key_name=str(k))
    primary = "\n".join(parts)
    if primary and classify_provider_failure_text(primary):
        return primary
    if include_result_fields:
        for rec in records:
            if not isinstance(rec, dict) or _dict_is_assertion_error(rec, allow_top_type=True):
                continue
            for k in ("result", "response", "output"):
                if isinstance(rec.get(k), str):
                    _collect(rec[k], 0, key_name=k)
    return "\n".join(parts)


def _assign_reply_failure(reply: Reply, *records: Any, include_result_fields: bool = False) -> None:
    classified = classify_provider_failure_text(
        _extract_structured_error_text(*records, include_result_fields=include_result_fields)
    )
    if classified:
        reply.failure = classified
    elif not reply.failure:
        reply.failure = "worker_reported_failure"


@dataclass
class Reply:
    output: str = ""
    failure: str = ""
    incomplete: bool = False
    models: set[str] = field(default_factory=set)
    billing: list[dict] = field(default_factory=list)
    session: str = ""
    # Observations only. Neither a board access nor a parent completion attests
    # to bidirectional delivery, descendant termination, or inclusive billing.
    children: set[str] = field(default_factory=set)
    board_seen: bool = False
    delegation_seen: bool = False
    notice_usd_floor: float = 0.0
    notice_events: list[dict] = field(default_factory=list)


_BILLING_MAX_INT_KEYS: frozenset[str] = frozenset(
    {
        "input_tokens",
        "prompt_tokens",
        "output_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "inputTokens",
        "outputTokens",
        "cacheReadInputTokens",
        "cacheCreationInputTokens",
        "input",
        "output",
        "total",
        "reasoning",
        "read",
        "write",
    }
)
_BILLING_MIN_INCL_CACHE_KEYS: frozenset[str] = frozenset(
    {"cached_input_tokens", "cached_tokens", "prompt_cache_hit_tokens"}
)
_BILLING_MAX_COST_KEYS: frozenset[str] = frozenset(
    {"cost", "step_cost_usd", "total_cost_usd", "costUSD", "cost_usd"}
)
_BILLING_PRIORITY_EVENT_TYPES: tuple[str, ...] = (
    "turn.completed",
    "step_finish",
    "result",
    "complete",
    "done",
    "turn.failed",
    "error",
)
_IGNORABLE_EVENT_TYPES: frozenset[str] = frozenset(
    {"debug", "log", "progress", "tool", "tool_result"}
)
_INTERNAL_DUP_META_KEYS: frozenset[str] = frozenset({"_json_dup_conflict", "_json_dup_keys"})


def strip_billing_dup_meta(val: Any) -> Any:
    """Recursively strip internal duplicate-key tracking metadata before forwarding objects externally."""
    if isinstance(val, dict):
        return {k: strip_billing_dup_meta(v) for k, v in val.items() if k not in _INTERNAL_DUP_META_KEYS}
    if isinstance(val, list):
        return [strip_billing_dup_meta(item) for item in val]
    return val


def _dict_has_any_incl_cache_key(d: dict[str, Any]) -> bool:
    if any(ck in d for ck in _BILLING_MIN_INCL_CACHE_KEYS):
        return True
    for det_k in ("prompt_tokens_details", "input_tokens_details"):
        det_v = d.get(det_k)
        if isinstance(det_v, dict) and "cached_tokens" in det_v:
            return True
    return False


def _json_val_has_dup_conflict(val: Any) -> bool:
    if isinstance(val, dict):
        return bool(val.get("_json_dup_conflict"))
    if isinstance(val, list):
        return any(_json_val_has_dup_conflict(item) for item in val)
    return False


def _json_vals_equal(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        ak = {k for k in a if k not in _INTERNAL_DUP_META_KEYS}
        bk = {k for k in b if k not in _INTERNAL_DUP_META_KEYS}
        return ak == bk and all(_json_vals_equal(a[k], b[k]) for k in ak)
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_vals_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _select_conservative_dup_value(key: str, vals: list[Any]) -> Any:
    if key == "type":
        str_vals = [v for v in vals if isinstance(v, str)]
        for prio_t in _BILLING_PRIORITY_EVENT_TYPES:
            if prio_t in str_vals:
                return prio_t
        if any(v is None for v in vals):
            return None
        non_ignorable = [v for v in vals if not (isinstance(v, str) and v in _IGNORABLE_EVENT_TYPES)]
        if non_ignorable:
            return non_ignorable[-1]
        return vals[-1]
    if key in _BILLING_MAX_INT_KEYS:
        valid_ints = [
            (_MAX_SAFE_TOKEN_INT if is_oversized_pos_token_num(v) else int(v))
            for v in vals
            if (type(v) is int and v >= 0) or is_oversized_pos_token_num(v)
        ]
        return max(valid_ints) if valid_ints else vals[-1]
    if key in _BILLING_MIN_INCL_CACHE_KEYS:
        valid_ints = [
            (_MAX_SAFE_TOKEN_INT if is_oversized_pos_token_num(v) else int(v))
            for v in vals
            if (type(v) is int and v >= 0) or is_oversized_pos_token_num(v)
        ]
        if valid_ints and len(valid_ints) == len(vals) and all(type(v) is int and v >= 0 for v in vals):
            return min(valid_ints)
        return next((v for v in vals if not (type(v) is int and v >= 0)), vals[-1])
    if key in _BILLING_MAX_COST_KEYS:
        valid_floats: list[float] = []
        for v in vals:
            ok_c, c_fl = safe_nonneg_cost_usd(v)
            if ok_c or c_fl > 0.0:
                valid_floats.append(c_fl)
        return max(valid_floats) if valid_floats else vals[-1]
    dict_vals = [v for v in vals if isinstance(v, dict)]
    if len(dict_vals) >= 2:
        any_incl_ck = [ck for ck in _BILLING_MIN_INCL_CACHE_KEYS if any(ck in dv for dv in dict_vals)]
        any_det_ck = [
            dk
            for dk in ("prompt_tokens_details", "input_tokens_details")
            if any(isinstance(dv.get(dk), dict) and "cached_tokens" in dv[dk] for dv in dict_vals)
        ]
        merged_pairs: list[tuple[str, Any]] = []
        for dv in dict_vals:
            dv_dups = dv.get("_json_dup_keys") if isinstance(dv.get("_json_dup_keys"), dict) else {}
            for dk, dsub in dv.items():
                if dk in _INTERNAL_DUP_META_KEYS:
                    continue
                if dk in dv_dups and isinstance(dv_dups[dk], list) and len(dv_dups[dk]) >= 2:
                    for raw_cand in dv_dups[dk]:
                        merged_pairs.append((dk, raw_cand))
                else:
                    merged_pairs.append((dk, dsub))
            if not _dict_has_any_incl_cache_key(dv):
                for ck in any_incl_ck:
                    merged_pairs.append((ck, 0))
                for det_k in any_det_ck:
                    merged_pairs.append((det_k, {"cached_tokens": 0}))
        merged = _decode_billing_json_object(merged_pairs)
        merged["_json_dup_conflict"] = True
        return merged
    if len(dict_vals) == 1:
        only_d = dict(dict_vals[0])
        only_d["_json_dup_conflict"] = True
        return only_d
    return vals[-1]


def _decode_billing_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    child_conflict = any(_json_val_has_dup_conflict(v) for _, v in pairs)
    if len({k for k, _ in pairs}) == len(pairs):
        out = dict(pairs)
        if child_conflict:
            out["_json_dup_conflict"] = True
        return out
    by_key: dict[str, list[Any]] = {}
    for k, v in pairs:
        by_key.setdefault(k, []).append(v)
    out = {}
    dup_conflicts: dict[str, list[Any]] = {}
    for k, vals in by_key.items():
        if (
            len(vals) == 1
            or (
                k != "errors"
                and not any(_json_val_has_dup_conflict(v) for v in vals)
                and all(_json_vals_equal(vals[0], v) for v in vals[1:])
            )
        ):
            out[k] = vals[-1]
            continue
        dup_conflicts[k] = vals
        out[k] = _select_conservative_dup_value(k, vals)
    if child_conflict or dup_conflicts:
        out["_json_dup_conflict"] = True
    if dup_conflicts:
        out["_json_dup_keys"] = dup_conflicts
    return out


_OVERSIZED_JSON_INT_SENTINEL = 10**20
_OVERSIZED_JSON_FLOAT_SENTINEL = 1e20


def _parse_billing_json_int(num_str: str) -> int:
    """Decode arbitrarily long JSON integer literals in O(1) without Python's 4300-digit ValueError."""
    trimmed = num_str.lstrip("+")
    is_neg = trimmed.startswith("-")
    digits = trimmed[1:] if is_neg else trimmed
    if len(digits) > 30:
        return -_OVERSIZED_JSON_INT_SENTINEL if is_neg else _OVERSIZED_JSON_INT_SENTINEL
    return int(num_str)


def _parse_billing_json_float(num_str: str) -> float:
    """Clamp overflowing scientific-notation JSON floats (e.g. ``1e500``) to a finite sentinel > _MAX_SAFE_COST_USD."""
    val = float(num_str)
    if val == float("inf"):
        return _OVERSIZED_JSON_FLOAT_SENTINEL
    if val == float("-inf"):
        return -_OVERSIZED_JSON_FLOAT_SENTINEL
    return val


def loads_billing_json(raw: str) -> Any:
    """Decode JSON while detecting duplicate conflicting keys and preserving high-cost billing floors."""
    return json.loads(
        raw,
        object_pairs_hook=_decode_billing_json_object,
        parse_int=_parse_billing_json_int,
        parse_float=_parse_billing_json_float,
    )


def _is_terminal_cli_kind(kind: Any) -> bool:
    return isinstance(kind, str) and kind in _TERMINAL_CLI_EVENT_KINDS


def _is_ignorable_cli_kind(kind: Any) -> bool:
    return isinstance(kind, str) and kind in _IGNORABLE_EVENT_TYPES


_INTERNAL_BILLING_NOTICE_KIND = "\x00_internal_billing_notice"

_EXPLICIT_USD_DIRECT_SCALAR_KEYS: tuple[str, ...] = (
    "total_cost_usd",
    "cost_usd",
    "costUSD",
    "step_cost_usd",
)
_EXPLICIT_USD_CONTAINER_SCALAR_KEYS: tuple[str, ...] = (
    *_EXPLICIT_USD_DIRECT_SCALAR_KEYS,
    "usd",
    "total_usd",
    "amount_usd",
    "total",
)
_EXPLICIT_USD_NESTED_CONTAINER_KEYS: tuple[str, ...] = (
    "part",
    "parts",
    "turn",
    "turns",
    "response",
    "responses",
    "http_response",
    "httpResponse",
    "output",
    "outputs",
    "msg",
    "message",
    "messages",
    "event",
    "events",
    "data",
    "payload",
    "result",
    "results",
    "delta",
    "item",
    "items",
    "content",
    "content_block",
    "content_blocks",
    "choices",
    "usage",
    "tokens",
    "billing",
    "body",
    "details",
    "detail",
    "error",
    "errors",
    "meta",
    "metadata",
)


def _iter_nested_container_dicts(
    val: Any, *, max_list_depth: int = 4
) -> tuple[list[dict[str, Any]], bool]:
    """Extract child dicts from either a dict or nested list container."""
    out: list[dict[str, Any]] = []
    overflow = False

    def _collect(cur: Any, ldepth: int) -> None:
        nonlocal overflow
        if isinstance(cur, dict):
            out.append(cur)
        elif isinstance(cur, list):
            if ldepth > max_list_depth:
                overflow = True
                return
            for el in cur:
                if isinstance(el, (dict, list)):
                    _collect(el, ldepth + 1)

    _collect(val, 0)
    return out, overflow


def extract_nested_explicit_usd_floor(
    event: dict[str, Any],
    _depth: int = 0,
    *,
    _in_cost_container: bool = False,
) -> tuple[bool, bool, float]:
    """Return ``(found_explicit_usd, all_valid, max_usd_floor)`` across nested dict/list envelopes."""
    if not isinstance(event, dict):
        return False, True, 0.0
    if _depth > 16:
        return True, False, 0.0
    found = False
    all_valid = True
    max_usd = 0.0
    dups = event.get("_json_dup_keys") if isinstance(event.get("_json_dup_keys"), dict) else {}

    scalar_keys = _EXPLICIT_USD_CONTAINER_SCALAR_KEYS if _in_cost_container else _EXPLICIT_USD_DIRECT_SCALAR_KEYS
    for sk in scalar_keys:
        vals: list[Any] = []
        if isinstance(dups.get(sk), list):
            vals.extend(dups[sk])
            if len(dups[sk]) > 1:
                all_valid = False
        elif sk in event:
            vals.append(event.get(sk))
        for raw_v in vals:
            if raw_v is None:
                continue
            found = True
            ok_v, fl_v = safe_nonneg_cost_usd(raw_v)
            if not ok_v:
                all_valid = False
            if fl_v > max_usd:
                max_usd = fl_v

    for ck in ("cost", "billing"):
        c_vals: list[Any] = []
        if isinstance(dups.get(ck), list):
            c_vals.extend(dups[ck])
            if len(dups[ck]) > 1:
                all_valid = False
        elif ck in event:
            c_vals.append(event.get(ck))
        for cv in c_vals:
            if cv is None:
                continue
            if isinstance(cv, dict):
                cf, cok, cfl = extract_nested_explicit_usd_floor(
                    cv, _depth + 1, _in_cost_container=True
                )
                if cf:
                    found = True
                    if not cok:
                        all_valid = False
                    if cfl > max_usd:
                        max_usd = cfl
                elif ck == "billing" and len(cv) > 0:
                    found = True
                    all_valid = False
            elif isinstance(cv, list):
                c_dicts, c_ovf = _iter_nested_container_dicts(cv)
                if c_ovf:
                    found = True
                    all_valid = False
                if not c_dicts:
                    found = True
                    all_valid = False
                for cd in c_dicts:
                    cf, cok, cfl = extract_nested_explicit_usd_floor(
                        cd, _depth + 1, _in_cost_container=True
                    )
                    if cf:
                        found = True
                        if not cok:
                            all_valid = False
                        if cfl > max_usd:
                            max_usd = cfl
            elif ck == "cost":
                found = True
                ok_c, fl_c = safe_nonneg_cost_usd(cv)
                if not ok_c:
                    all_valid = False
                if fl_c > max_usd:
                    max_usd = fl_c
            else:
                found = True
                all_valid = False

    if any(k in event or k in dups for k in ("modelUsage", "model_usage")):
        mu_found, mu_cost, *_mu_toks, mu_conflict = extract_model_usage_floor(event, recursive=False)
        if mu_found or mu_conflict:
            found = True
            if mu_conflict:
                all_valid = False
            if mu_cost > max_usd:
                max_usd = mu_cost

    for nk in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
        if nk in ("cost", "billing"):
            continue
        raw_subs: list[Any] = []
        if isinstance(dups.get(nk), list):
            raw_subs.extend(dups[nk])
        elif nk in event:
            raw_subs.append(event.get(nk))
        for raw_sub in raw_subs:
            if not isinstance(raw_sub, (dict, list)):
                continue
            sub_dicts, sub_ovf = _iter_nested_container_dicts(raw_sub)
            if sub_ovf:
                found = True
                all_valid = False
            for sd in sub_dicts:
                sf, sok, sfl = extract_nested_explicit_usd_floor(
                    sd, _depth + 1, _in_cost_container=_in_cost_container
                )
                if sf:
                    found = True
                    if not sok:
                        all_valid = False
                    if sfl > max_usd:
                        max_usd = sfl
    return found, all_valid, max_usd


def _event_carries_any_billing_signal(event: dict[str, Any], _depth: int = 0) -> bool:
    if not isinstance(event, dict) or _depth > 16:
        return False
    if _depth == 0 and extract_nested_explicit_usd_floor(event)[0]:
        return True
    billing_keys = (*_BILLING_MAX_COST_KEYS, "usage", "tokens", "billing", "modelUsage", "model_usage")
    dups = event.get("_json_dup_keys") if isinstance(event.get("_json_dup_keys"), dict) else {}
    for bk in billing_keys:
        if event.get(bk) is not None:
            return True
        if isinstance(dups.get(bk), list) and any(v is not None for v in dups[bk]):
            return True
    for sub_k in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
        raw_subs: list[Any] = []
        if isinstance(dups.get(sub_k), list):
            raw_subs.extend(dups[sub_k])
        elif sub_k in event:
            raw_subs.append(event.get(sub_k))
        for raw_sub in raw_subs:
            if not isinstance(raw_sub, (dict, list)):
                continue
            sub_dicts, sub_ovf = _iter_nested_container_dicts(raw_sub)
            if sub_ovf:
                return True
            for sd in sub_dicts:
                if _event_carries_any_billing_signal(sd, _depth + 1):
                    return True
    return False


def _event_carries_explicit_usd_billing(event: dict[str, Any]) -> bool:
    return extract_nested_explicit_usd_floor(event)[0]


def _promote_kind_for_event_field(
    base_kind: str | None,
    event: dict[str, Any],
    *,
    protocol: str = "",
    has_dup_type: bool = False,
    from_event_only: bool = False,
) -> str | None:
    dup_keys = event.get("_json_dup_keys")
    if isinstance(dup_keys, dict) and isinstance(dup_keys.get("event"), list):
        for ev_c in dup_keys["event"]:
            if is_failure_event_kind(ev_c):
                if not is_failure_event_kind(base_kind) and not _is_terminal_cli_kind(base_kind):
                    return ev_c
        if _is_ignorable_cli_kind(base_kind):
            return "error"
    if "event" in event and event["event"] is not None:
        ev_val = event["event"]
        if type(ev_val) is str:
            if (
                is_failure_event_kind(ev_val)
                and not is_failure_event_kind(base_kind)
                and not _is_terminal_cli_kind(base_kind)
            ):
                return ev_val
            if _is_ignorable_cli_kind(base_kind) and _is_terminal_cli_kind(ev_val):
                return ev_val
        elif isinstance(ev_val, dict):
            if _is_ignorable_cli_kind(base_kind) and (
                inspect_error_and_status_flags(
                    ev_val, check_nested_type=True, allow_recoverable_tool_items=False
                )[0]
                or _is_terminal_cli_kind(ev_val.get("type"))
            ):
                return "error"
        elif _is_ignorable_cli_kind(base_kind):
            return "error"
    if _is_ignorable_cli_kind(base_kind):
        if has_dup_type or bool(event.get("_json_dup_conflict")):
            return "error"
        has_exp_usd, exp_usd_ok, _exp_usd_fl = extract_nested_explicit_usd_floor(event)
        if has_exp_usd and not exp_usd_ok:
            return "error"
        ign_err, ign_bad = inspect_error_and_status_flags(event, allow_recoverable_tool_items=False)
        if ign_bad:
            return "error"
        if ign_err:
            if base_kind in ("debug", "log", "progress"):
                return "error"
            if (
                _record_has_http_failure_status(event, allow_recoverable_tool_items=False)
                or has_exp_usd
                or _event_carries_any_billing_signal(event)
            ):
                return "error"
        base_k_low = str(base_kind or "").strip().lower()
        allow_typed_notice_usage = protocol != "agy" and base_k_low in ("tool", "tool_result", "progress")
        if has_exp_usd or (
            (from_event_only or allow_typed_notice_usage) and _event_carries_any_billing_signal(event)
        ):
            return _INTERNAL_BILLING_NOTICE_KIND
    return base_kind


def resolve_protocol_event_kind(protocol: str, event: dict[str, Any]) -> str | None:
    """Resolve ``event['type']`` (or ``event['event']``) under protocol-specific billing/error priority."""
    dup_keys = event.get("_json_dup_keys")
    if isinstance(dup_keys, dict):
        for tk_chk in ("type", "event"):
            if isinstance(dup_keys.get(tk_chk), list) and any(
                isinstance(v, str) and "\x00" in v for v in dup_keys[tk_chk]
            ):
                return "error"
    if (isinstance(event.get("type"), str) and "\x00" in event["type"]) or (
        isinstance(event.get("event"), str) and "\x00" in event["event"]
    ):
        return "error"
    if "type" not in event:
        if isinstance(dup_keys, dict) and "event" in dup_keys:
            return "error"
        ev_raw = event.get("event")
        if ev_raw is None:
            return None
        if type(ev_raw) is str:
            return _promote_kind_for_event_field(ev_raw, event, protocol=protocol, from_event_only=True)
        if isinstance(ev_raw, dict):
            ev_err, ev_bad = inspect_error_and_status_flags(
                ev_raw, check_nested_type=True, allow_recoverable_tool_items=False
            )
            if ev_err or ev_bad:
                return "error"
            ev_t = ev_raw.get("type")
            if type(ev_t) is str:
                if "\x00" in ev_t:
                    return "error"
                return _promote_kind_for_event_field(ev_t, event, protocol=protocol, from_event_only=True)
            if ev_t is None:
                return _promote_kind_for_event_field(None, event, protocol=protocol, from_event_only=True)
            return "error"
        return "error"
    if not (isinstance(dup_keys, dict) and isinstance(dup_keys.get("type"), list) and len(dup_keys["type"]) > 0):
        raw_t = event["type"]
        if not (raw_t is None or type(raw_t) is str):
            return "error"
        return _promote_kind_for_event_field(raw_t, event, protocol=protocol)
    cands = list(dup_keys["type"])
    if any(not (v is None or type(v) is str) for v in cands):
        return "error"
    if protocol == "codex":
        prio_order: tuple[Any, ...] = (
            "turn.completed",
            "turn.failed",
            "response.failed",
            "item.failed",
            "error",
            "failed",
            "failure",
            "item.completed",
            "thread.started",
            "session.started",
        )
    elif protocol == "opencode":
        prio_order = (
            "step_finish",
            "error",
            "step_error",
            "step-error",
            "turn.failed",
            "response.failed",
            "failed",
            "failure",
            "text",
            "session.started",
        )
    elif protocol == "agy":
        prio_order = (
            "result",
            "complete",
            "done",
            "error",
            "turn.failed",
            "response.failed",
            "failed",
            "failure",
            "tool_call",
            "tool",
            "tool_use",
            "system",
            "session.started",
        )
    else:
        prio_order = (
            "result",
            "complete",
            "done",
            None,
            "error",
            "turn.failed",
            "response.failed",
            "item.failed",
            "step_error",
            "failed",
            "failure",
            "assistant",
            "system",
            "session.started",
        )
    for prio_t in prio_order:
        if prio_t is None:
            if any(v is None for v in cands):
                return _promote_kind_for_event_field(None, event, protocol=protocol, has_dup_type=True)
        elif any(isinstance(v, str) and v == prio_t for v in cands):
            return _promote_kind_for_event_field(prio_t, event, protocol=protocol, has_dup_type=True)
    non_ign = [v for v in cands if not (isinstance(v, str) and v in _IGNORABLE_EVENT_TYPES)]
    resolved = non_ign[-1] if non_ign else cands[-1]
    return _promote_kind_for_event_field(resolved, event, protocol=protocol, has_dup_type=True)


def normalize_opencode_tokens_dict(usage: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Normalize a single OpenCode ``part.tokens`` dictionary into ``norm_usage`` and ``cache_ok``."""
    if "cache" not in usage:
        cache_ok = True
        cache: dict[str, Any] = {}
    elif isinstance(usage.get("cache"), dict):
        cache_ok = True
        cache = usage["cache"]
    else:
        cache_ok = False
        cache = {}
    norm_usage: dict[str, Any] = {
        "input_tokens": usage.get("input"),
        "cache_read_input_tokens": cache.get("read", 0) if cache_ok else None,
        "cache_creation_input_tokens": cache.get("write", 0) if cache_ok else 0,
        "output_tokens": usage.get("output"),
    }
    if "total" in usage:
        norm_usage["total_tokens"] = usage.get("total")
    if "reasoning" in usage:
        norm_usage["reasoning_tokens"] = usage.get("reasoning")
    extra_tok_keys = set(usage) - ({"input", "output", "reasoning", "total", "cache"} | _INTERNAL_DUP_META_KEYS)
    extra_cache_keys = (set(cache) - ({"read", "write"} | _INTERNAL_DUP_META_KEYS)) if cache_ok else set()
    if extra_tok_keys or extra_cache_keys:
        norm_usage["_unmodeled_token_fields"] = {
            **{f"tokens.{k}": usage[k] for k in sorted(extra_tok_keys)},
            **{f"cache.{k}": cache[k] for k in sorted(extra_cache_keys)},
        }
    if usage.get("_json_dup_conflict") or cache.get("_json_dup_conflict"):
        norm_usage["_json_dup_conflict"] = True
    return norm_usage, cache_ok


def _coerce_opencode_or_std_usage_dict(d: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
    """Normalize either an OpenCode ``tokens`` dict or a standard ``usage`` dict into ``(norm_usage, cache_ok)`` pairs."""
    is_oc_shape = (
        any(k in d for k in ("input", "output", "cache", "reasoning", "total"))
        and not any(k in d for k in ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "total_tokens"))
    )
    if is_oc_shape:
        t_dups = d.get("_json_dup_keys")
        if isinstance(t_dups, dict) and isinstance(t_dups.get("cache"), list):
            out_pairs: list[tuple[dict[str, Any], bool]] = []
            for c_cand in t_dups["cache"]:
                nu, cok = normalize_opencode_tokens_dict({**d, "cache": c_cand})
                nu["_json_dup_conflict"] = True
                out_pairs.append((nu, cok))
            return out_pairs
        return [normalize_opencode_tokens_dict(d)]
    return [(dict(d), not bool(d.get("_json_dup_conflict")))]


def normalize_opencode_usage_candidates(
    item: dict[str, Any], raw_event: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool, bool]:
    """Collect and normalize all OpenCode ``part.tokens``, ``part.usage``, ``event.tokens``, and ``event.usage`` candidates."""
    raw_dicts: list[dict[str, Any]] = []
    had_conflict = False
    ev_dups = raw_event.get("_json_dup_keys")
    part_cands: list[dict[str, Any]] = []
    if isinstance(ev_dups, dict) and isinstance(ev_dups.get("part"), list):
        had_conflict = True
        for p in ev_dups["part"]:
            if isinstance(p, dict):
                part_cands.append(p)
            elif p is not None:
                had_conflict = True
    elif isinstance(item, dict) and item:
        part_cands.append(item)

    def _collect_from_container(cont: dict[str, Any]) -> None:
        nonlocal had_conflict
        c_dups = cont.get("_json_dup_keys")
        for key_u in ("tokens", "usage"):
            if isinstance(c_dups, dict) and isinstance(c_dups.get(key_u), list):
                had_conflict = True
                for cand_u in c_dups[key_u]:
                    if isinstance(cand_u, dict):
                        raw_dicts.append(cand_u)
                    else:
                        had_conflict = True
            elif key_u in cont:
                val_u = cont.get(key_u)
                if isinstance(val_u, dict):
                    raw_dicts.append(val_u)
                else:
                    had_conflict = True

    for p_d in part_cands:
        _collect_from_container(p_d)
    _collect_from_container(raw_event)

    norm_list: list[dict[str, Any]] = []
    all_cache_ok = True
    for rd in raw_dicts:
        for nu, cok in _coerce_opencode_or_std_usage_dict(rd):
            if not cok or nu.get("_json_dup_conflict"):
                all_cache_ok = False
                had_conflict = True
            norm_list.append(nu)
    if not norm_list:
        return None, [], False, had_conflict
    if len(norm_list) >= 2:
        had_conflict = True
    return norm_list[0], (norm_list if len(norm_list) >= 2 else []), all_cache_ok, had_conflict


def extract_opencode_alt_norm_usages(
    item: dict[str, Any], raw_event: dict[str, Any]
) -> list[dict[str, Any]]:
    """Collect normalized alternative ``usage`` dicts from OpenCode ``part`` / ``tokens`` / ``usage`` / ``cache`` objects."""
    _, alt_norm, _, _ = normalize_opencode_usage_candidates(item, raw_event)
    return alt_norm


def flatten_agy_result_envelope(event: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Flatten an AGY terminal ``result`` envelope without losing outer duplicate-key evidence or high-cost floors."""
    merged_dups: dict[str, list[Any]] = {}
    for src_d in (event, result):
        src_dups = src_d.get("_json_dup_keys")
        if isinstance(src_dups, dict):
            for dk, dvals in src_dups.items():
                if isinstance(dvals, list):
                    merged_dups.setdefault(dk, []).extend(dvals)
    has_conflict = bool(event.get("_json_dup_conflict") or result.get("_json_dup_conflict"))
    flattened: dict[str, Any] = {
        **{k: v for k, v in event.items() if k not in _INTERNAL_DUP_META_KEYS},
        **{k: v for k, v in result.items() if k not in _INTERNAL_DUP_META_KEYS},
    }
    for k in (set(event) & set(result)) - ({"type", "result"} | _INTERNAL_DUP_META_KEYS):
        ev_v = event[k]
        res_v = result[k]
        if not _json_vals_equal(ev_v, res_v):
            merged_dups.setdefault(k, []).extend([ev_v, res_v])
            if (
                k in _BILLING_MAX_COST_KEYS
                or k in _BILLING_MAX_INT_KEYS
                or k in _BILLING_MIN_INCL_CACHE_KEYS
                or k == "usage"
            ):
                flattened[k] = _select_conservative_dup_value(k, [ev_v, res_v])
                has_conflict = True
    if isinstance(result.get("type"), str):
        flattened["_result_error_type"] = result["type"]
    flattened["type"] = "result"
    flattened["result"] = result.get("response")
    if has_conflict:
        flattened["_json_dup_conflict"] = True
    if merged_dups:
        flattened["_json_dup_keys"] = merged_dups
    return flattened


def _reconcile_opencode_cost_keys(
    item: dict[str, Any], raw_event: dict[str, Any], key_names: tuple[str, ...]
) -> tuple[bool, Any, bool]:
    candidates: list[Any] = []
    dup_cost_conflict = False
    for k_name in key_names:
        if k_name in item:
            candidates.append(item.get(k_name))
            if isinstance(item.get("_json_dup_keys"), dict) and k_name in item["_json_dup_keys"]:
                dup_cost_conflict = True
                candidates.extend(item["_json_dup_keys"][k_name])
        ev_dups_sc = raw_event.get("_json_dup_keys")
        if isinstance(ev_dups_sc, dict) and isinstance(ev_dups_sc.get("part"), list):
            for p_sc in ev_dups_sc["part"]:
                if isinstance(p_sc, dict) and k_name in p_sc:
                    dup_cost_conflict = True
                    candidates.append(p_sc.get(k_name))
        if k_name in raw_event:
            candidates.append(raw_event.get(k_name))
            if isinstance(raw_event.get("_json_dup_keys"), dict) and k_name in raw_event["_json_dup_keys"]:
                dup_cost_conflict = True
                candidates.extend(raw_event["_json_dup_keys"][k_name])
    if not candidates:
        return False, None, False
    valid_nums: list[float] = []
    nones = 0
    invalids = 0
    for val in candidates:
        if val is None:
            nones += 1
        else:
            ok_c, c_fl = safe_nonneg_cost_usd(val)
            if ok_c:
                valid_nums.append(c_fl)
            else:
                invalids += 1
                if c_fl > 0.0:
                    valid_nums.append(c_fl)
    if invalids > 0 or not valid_nums:
        return True, (max(valid_nums) if valid_nums else None), True
    conflict = dup_cost_conflict or (nones > 0) or (len(valid_nums) >= 2 and abs(max(valid_nums) - min(valid_nums)) > 1e-9)
    return True, max(valid_nums), conflict


def reconcile_opencode_step_cost(
    item: dict[str, Any], raw_event: dict[str, Any]
) -> tuple[bool, Any, bool]:
    """Reconcile nested/top-level ``cost`` and ``step_cost_usd`` without losing positive floors or hiding conflicts."""
    return _reconcile_opencode_cost_keys(item, raw_event, ("cost", "step_cost_usd"))


def reconcile_opencode_total_cost(
    item: dict[str, Any], raw_event: dict[str, Any]
) -> tuple[bool, Any, bool]:
    """Reconcile nested/top-level ``total_cost_usd`` on OpenCode events."""
    return _reconcile_opencode_cost_keys(item, raw_event, ("total_cost_usd",))


def resolve_opencode_step_id(
    item: dict[str, Any], raw_event: dict[str, Any], *, part_is_dict: bool
) -> tuple[bool, str]:
    """Return ``(id_valid, canonical_str_id)``. Non-string, blank, or duplicate-conflicting IDs fail closed."""
    if part_is_dict and isinstance(item.get("_json_dup_keys"), dict) and "id" in item["_json_dup_keys"]:
        return False, ""
    if isinstance(raw_event.get("_json_dup_keys"), dict):
        if "id" in raw_event["_json_dup_keys"]:
            return False, ""
        raw_parts = raw_event["_json_dup_keys"].get("part")
        if isinstance(raw_parts, list) and len(raw_parts) >= 2:
            part_ids: list[str] = []
            for p_cand in raw_parts:
                if not isinstance(p_cand, dict):
                    return False, ""
                if isinstance(p_cand.get("_json_dup_keys"), dict) and "id" in p_cand["_json_dup_keys"]:
                    return False, ""
                if "id" in p_cand:
                    pid = p_cand.get("id")
                    if not isinstance(pid, str) or not pid.strip():
                        return False, ""
                    part_ids.append(pid)
                elif "id" in raw_event:
                    eid = raw_event.get("id")
                    if not isinstance(eid, str) or not eid.strip():
                        return False, ""
                    part_ids.append(eid)
                else:
                    return False, ""
            if len(set(part_ids)) != 1:
                return False, ""
    if part_is_dict and "id" in item:
        chosen = item.get("id")
    elif "id" in raw_event:
        chosen = raw_event.get("id")
    else:
        return False, ""
    if not isinstance(chosen, str) or not chosen.strip():
        return False, ""
    return True, chosen


_NESTED_SCOPE_WRAPPERS = (
    "part",
    "turn",
    "response",
    "output",
    "msg",
    "event",
    "data",
    "message",
    "result",
    "delta",
    "item",
    "content_block",
)
_NESTED_LIST_WRAPPERS = (
    "choices",
    "output",
    "content",
    "items",
    "parts",
)
_NON_ASSISTANT_ROLES = ("user", "system", "tool", "tool_result", "developer", "human")


def _is_ignorable_nested_child(nd: dict[str, Any]) -> bool:
    nt = str(nd.get("type") or "").strip().lower()
    nr = str(nd.get("role") or "").strip().lower()
    return nt in _IGNORABLE_EVENT_TYPES or nr in _NON_ASSISTANT_ROLES


def resolve_event_session_scope(
    event: dict[str, Any], *, part: dict[str, Any] | None = None
) -> tuple[bool, str | None]:
    """Return ``(scope_valid, session_or_none)`` across ``session_id``/``sessionID``/``thread_id`` recursively."""
    if part is not None and not isinstance(part, dict):
        return False, None
    found_any = False
    invalid_scope = False
    vals: list[str] = []

    def _walk_scope(nd: dict[str, Any], depth: int) -> None:
        nonlocal found_any, invalid_scope
        if depth > 0 and _is_ignorable_nested_child(nd):
            return
        c_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
        for kn in ("session_id", "sessionID", "thread_id"):
            if kn in nd:
                found_any = True
                v = nd.get(kn)
                if not isinstance(v, str) or not v.strip():
                    invalid_scope = True
                    return
                vals.append(v.strip())
            if isinstance(c_dups.get(kn), list):
                found_any = True
                for av in c_dups[kn]:
                    if not isinstance(av, str) or not av.strip():
                        invalid_scope = True
                        return
                    vals.append(av.strip())
        for sub_k in _NESTED_SCOPE_WRAPPERS:
            if isinstance(c_dups.get(sub_k), list):
                for p_alt in c_dups[sub_k]:
                    if isinstance(p_alt, dict):
                        if depth >= 16:
                            invalid_scope = True
                            return
                        _walk_scope(p_alt, depth + 1)
                        if invalid_scope:
                            return
                    elif p_alt is not None and sub_k == "part":
                        invalid_scope = True
                        return
            elif isinstance(nd.get(sub_k), dict):
                if depth >= 16:
                    invalid_scope = True
                    return
                _walk_scope(nd[sub_k], depth + 1)
                if invalid_scope:
                    return
        for lk in _NESTED_LIST_WRAPPERS:
            list_cands: list[Any] = []
            if isinstance(c_dups.get(lk), list):
                for l_alt in c_dups[lk]:
                    if isinstance(l_alt, list):
                        list_cands.extend(l_alt)
            elif isinstance(nd.get(lk), list):
                list_cands.extend(nd[lk])
            for elem in list_cands:
                if isinstance(elem, dict):
                    if depth >= 16:
                        invalid_scope = True
                        return
                    _walk_scope(elem, depth + 1)
                    if invalid_scope:
                        return

    _walk_scope(event, 0)
    if not invalid_scope and part is not None and part is not event.get("part"):
        _walk_scope(part, 1)
    if invalid_scope:
        return False, None
    if not found_any:
        return True, None
    uniq = set(vals)
    if len(uniq) != 1:
        return False, None
    return True, next(iter(uniq))


def _collect_codex_turn_and_request_ids(
    event: dict[str, Any], *, include_request_id: bool = True
) -> tuple[bool, bool, list[str], list[str]]:
    """Return ``(found_any_id, valid_ids, tid_vals, rid_vals)`` across recursive wrapper envelopes."""
    tid_vals: list[str] = []
    rid_vals: list[str] = []
    found_any_id = False
    invalid_id = False

    def _collect_ids(nd: dict[str, Any], depth: int) -> None:
        nonlocal found_any_id, invalid_id
        if depth > 0 and _is_ignorable_nested_child(nd):
            return
        dups = nd.get("_json_dup_keys")
        if isinstance(dups, dict) and ("turn_id" in dups or (include_request_id and "request_id" in dups)):
            found_any_id = True
            invalid_id = True
            return
        if "turn_id" in nd:
            found_any_id = True
            tv = nd.get("turn_id")
            if not isinstance(tv, str) or not tv.strip():
                invalid_id = True
                return
            tid_vals.append(tv)
        if include_request_id and "request_id" in nd:
            found_any_id = True
            rv = nd.get("request_id")
            if not isinstance(rv, str) or not rv.strip():
                invalid_id = True
                return
            rid_vals.append(rv)
        for sk in _NESTED_SCOPE_WRAPPERS:
            if isinstance(dups, dict) and isinstance(dups.get(sk), list):
                for alt_sub in dups[sk]:
                    if isinstance(alt_sub, dict):
                        if depth >= 16:
                            found_any_id = True
                            invalid_id = True
                            return
                        _collect_ids(alt_sub, depth + 1)
                        if invalid_id:
                            return
            elif isinstance(nd.get(sk), dict):
                if depth >= 16:
                    found_any_id = True
                    invalid_id = True
                    return
                _collect_ids(nd[sk], depth + 1)
                if invalid_id:
                    return
        for lk in _NESTED_LIST_WRAPPERS:
            list_cands: list[Any] = []
            if isinstance(dups, dict) and isinstance(dups.get(lk), list):
                for l_alt in dups[lk]:
                    if isinstance(l_alt, list):
                        list_cands.extend(l_alt)
            elif isinstance(nd.get(lk), list):
                list_cands.extend(nd[lk])
            for elem in list_cands:
                if isinstance(elem, dict):
                    if depth >= 16:
                        found_any_id = True
                        invalid_id = True
                        return
                    _collect_ids(elem, depth + 1)
                    if invalid_id:
                        return

    _collect_ids(event, 0)
    if invalid_id or len(set(tid_vals)) > 1 or (include_request_id and len(set(rid_vals)) > 1):
        return found_any_id, False, tid_vals, rid_vals
    return found_any_id, True, tid_vals, rid_vals


def has_malformed_codex_ids(event: dict[str, Any]) -> bool:
    """Return True only when ``turn_id`` or ``request_id`` is non-string, blank, duplicate-keyed, or conflicting ``turn_id``."""
    _found, valid_t_only, tid_vals, _ = _collect_codex_turn_and_request_ids(event, include_request_id=False)
    if not valid_t_only or len(set(tid_vals)) > 1:
        return True
    # Also check for malformed/blank/duplicate-key `request_id` values while allowing distinct valid nested request_ids:
    bad_rid = False

    def _scan_bad_rid(nd: dict[str, Any], depth: int) -> None:
        nonlocal bad_rid
        if depth > 0 and _is_ignorable_nested_child(nd):
            return
        dups = nd.get("_json_dup_keys")
        if isinstance(dups, dict) and "request_id" in dups:
            bad_rid = True
            return
        if "request_id" in nd:
            rv = nd.get("request_id")
            if not isinstance(rv, str) or not rv.strip():
                bad_rid = True
                return
        for sk in _NESTED_SCOPE_WRAPPERS:
            if isinstance(dups, dict) and isinstance(dups.get(sk), list):
                for alt_sub in dups[sk]:
                    if isinstance(alt_sub, dict):
                        if depth >= 16:
                            bad_rid = True
                            return
                        _scan_bad_rid(alt_sub, depth + 1)
                        if bad_rid:
                            return
            elif isinstance(nd.get(sk), dict):
                if depth >= 16:
                    bad_rid = True
                    return
                _scan_bad_rid(nd[sk], depth + 1)
                if bad_rid:
                    return
        for lk in _NESTED_LIST_WRAPPERS:
            list_cands: list[Any] = []
            if isinstance(dups, dict) and isinstance(dups.get(lk), list):
                for l_alt in dups[lk]:
                    if isinstance(l_alt, list):
                        list_cands.extend(l_alt)
            elif isinstance(nd.get(lk), list):
                list_cands.extend(nd[lk])
            for elem in list_cands:
                if isinstance(elem, dict):
                    if depth >= 16:
                        bad_rid = True
                        return
                    _scan_bad_rid(elem, depth + 1)
                    if bad_rid:
                        return

    _scan_bad_rid(event, 0)
    return bad_rid


def extract_codex_request_id(event: dict[str, Any]) -> tuple[bool, str | None]:
    """Return ``(valid, unique_request_id_or_none)`` across top-level and nested wrappers."""
    _found, valid, _tids, rids = _collect_codex_turn_and_request_ids(event)
    if not valid:
        return False, None
    return True, (rids[0] if rids else None)


def extract_codex_request_ids(event: dict[str, Any]) -> tuple[bool, frozenset[str]]:
    """Return ``(valid, frozenset_of_request_ids)`` across top-level and nested wrappers."""
    if has_malformed_codex_ids(event):
        return False, frozenset()
    _found, _valid, _tids, rids = _collect_codex_turn_and_request_ids(event, include_request_id=True)
    return True, frozenset(r.strip() for r in rids if isinstance(r, str) and r.strip())


class CodexTurnRequestTracker:
    """Tracks request-id sets across terminal events sharing ``(session, turn_id)`` without splitting turn keys."""

    def __init__(self) -> None:
        self._first_rids_by_tid: dict[tuple[Any, str], frozenset[str]] = {}
        self._untagged_tids: set[tuple[Any, str]] = set()
        self._mixed_tids: set[tuple[Any, str]] = set()

    def observe_terminal(
        self, sess: Any, tid: str, event: dict[str, Any]
    ) -> tuple[bool, frozenset[str], bool]:
        tkey = (sess, tid)
        rids_ok, rids_fin = extract_codex_request_ids(event)
        if not rids_ok:
            self._mixed_tids.add(tkey)
            return False, frozenset(), True
        if rids_fin:
            if tkey in self._untagged_tids:
                self._mixed_tids.add(tkey)
            first_rids = self._first_rids_by_tid.get(tkey)
            if first_rids is None:
                self._first_rids_by_tid[tkey] = rids_fin
            elif rids_fin != first_rids:
                self._mixed_tids.add(tkey)
        else:
            self._untagged_tids.add(tkey)
            if tkey in self._first_rids_by_tid:
                self._mixed_tids.add(tkey)
        return True, rids_fin, (tkey in self._mixed_tids)


def resolve_codex_turn_key(
    event: dict[str, Any],
    anon_idx: int,
    *,
    include_session: bool = True,
    ambient_session: Any = None,
    default_epoch: int = 0,
) -> tuple[bool, Any, int]:
    """Return ``(id_valid, disjoint_key, next_anon_idx)``. Non-string, blank, or duplicate-conflicting IDs fail closed."""
    sess_id: Any = None
    if include_session:
        sess_ok, raw_sess = resolve_event_session_scope(event)
        if not sess_ok:
            return False, ("codex_anon", anon_idx), anon_idx + 1
        if raw_sess is not None:
            sess_id = raw_sess
        elif isinstance(ambient_session, tuple) and ambient_session and ambient_session[0] == "bad_ambient":
            return False, ("codex_anon", anon_idx), anon_idx + 1
        else:
            sess_id = ambient_session

    if has_malformed_codex_ids(event):
        return False, ("codex_anon", anon_idx), anon_idx + 1
    found_t, valid_t, tid_vals, _ = _collect_codex_turn_and_request_ids(event, include_request_id=False)
    if found_t:
        if not valid_t or len(set(tid_vals)) != 1:
            return False, ("codex_anon", anon_idx), anon_idx + 1
        chosen_t = str(tid_vals[0])
        return (
            True,
            (("codex_id", sess_id, chosen_t) if include_session else ("codex_id", chosen_t)),
            anon_idx,
        )
    found_any_id, valid_ids, _tids_all, rid_vals = _collect_codex_turn_and_request_ids(event, include_request_id=True)
    if not found_any_id:
        return (
            True,
            (
                ("codex_default", sess_id, default_epoch)
                if include_session
                else ("codex_default", default_epoch)
            ),
            anon_idx,
        )
    if not valid_ids or not rid_vals:
        return False, ("codex_anon", anon_idx), anon_idx + 1
    chosen = str(rid_vals[0])
    return (
        True,
        (("codex_id", sess_id, chosen) if include_session else ("codex_id", chosen)),
        anon_idx,
    )


_CDX_SENTINEL_UNTAGGED_TS = ("_cdx_sentinel", "untagged_ts")
_CDX_SENTINEL_COMPETING_UNTAGGED = ("_cdx_sentinel", "competing_untagged")
_CDX_SENTINEL_BAD_TID = ("_cdx_sentinel", "bad_tid")


def find_codex_turn_id_on_event(
    nd: dict[str, Any], depth_t: int = 0, *, allow_request_id_fallback: bool = True
) -> tuple[bool, bool, str]:
    """Return ``(found_turn_key, id_valid, turn_id_str)`` searching ``nd`` and nested wrappers."""
    if has_malformed_codex_ids(nd):
        return True, False, ""
    if not allow_request_id_fallback:
        found_t, valid_t, tid_vals, _ = _collect_codex_turn_and_request_ids(nd, include_request_id=False)
        if not found_t:
            return False, True, ""
        if not valid_t or not tid_vals:
            return True, False, ""
        return True, True, str(tid_vals[0])
    ok_t, tk_t, _ = resolve_codex_turn_key(nd, 0, include_session=False)
    if not ok_t:
        return True, False, ""
    if isinstance(tk_t, tuple) and len(tk_t) == 2 and tk_t[0] == "codex_id":
        return True, True, str(tk_t[1])
    return False, True, ""


def collect_raw_model_usage_maps(
    event: dict[str, Any],
    *,
    recursive: bool = True,
    stop_keys: tuple[str, ...] = (),
    _depth: int = 0,
) -> tuple[list[Any], bool]:
    """Collect raw ``modelUsage`` / ``model_usage`` map candidates across ``event`` and nested envelopes."""
    if not isinstance(event, dict):
        return [], False
    if _depth > 16:
        return [], True
    if _depth > 0 and _is_ignorable_nested_child(event):
        return [], False
    cands: list[Any] = []
    had_conflict = False
    dups = event.get("_json_dup_keys") if isinstance(event.get("_json_dup_keys"), dict) else {}
    seen_mu_keys = 0
    for mu_key in ("modelUsage", "model_usage"):
        if isinstance(dups.get(mu_key), list):
            had_conflict = True
            seen_mu_keys += 1
            cands.extend(dups[mu_key])
        elif mu_key in event:
            seen_mu_keys += 1
            cands.append(event.get(mu_key))
    if seen_mu_keys > 1:
        had_conflict = True
    oc_raw = event.get("_opencode_mu_raw")
    if isinstance(oc_raw, dict) and oc_raw is not event:
        oc_cands, oc_cf = collect_raw_model_usage_maps(
            oc_raw, recursive=recursive, stop_keys=stop_keys, _depth=_depth + 1
        )
        if oc_cf:
            had_conflict = True
        if oc_cands:
            cands.extend(oc_cands)
    if recursive:
        for nk in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
            if nk in stop_keys:
                continue
            raw_subs: list[Any] = []
            if isinstance(dups.get(nk), list):
                if len(dups[nk]) > 1:
                    had_conflict = True
                raw_subs.extend(dups[nk])
            elif nk in event:
                raw_subs.append(event.get(nk))
            for raw_sub in raw_subs:
                if not isinstance(raw_sub, (dict, list)):
                    continue
                sub_dicts, sub_ovf = _iter_nested_container_dicts(raw_sub)
                if sub_ovf:
                    had_conflict = True
                for sd in sub_dicts:
                    sub_cands, sub_cf = collect_raw_model_usage_maps(
                        sd, recursive=True, stop_keys=stop_keys, _depth=_depth + 1
                    )
                    if sub_cf:
                        had_conflict = True
                    if sub_cands:
                        cands.extend(sub_cands)
    return cands, had_conflict


_MU_LIST_ELEM_STEP_ID_GROUPS: tuple[tuple[str, ...], ...] = (
    ("step_id", "stepID"),
    ("tool_call_id", "toolCallId", "call_id", "callId", "tool_use_id", "toolUseId"),
    ("item_id", "itemId"),
    ("request_id", "requestId"),
    ("turn_id", "turnId"),
    ("id", "event_id", "eventId"),
    ("message_id", "messageID"),
)


def _extract_mu_list_elem_step_key(nd: dict[str, Any]) -> tuple[bool, tuple[str, str] | None]:
    nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
    for grp in _MU_LIST_ELEM_STEP_ID_GROUPS:
        canon_tag = grp[0]
        vals: list[str] = []
        saw_invalid = False
        for fk in grp:
            raw_vs = (
                list(nd_dups[fk])
                if isinstance(nd_dups.get(fk), list)
                else ([nd.get(fk)] if fk in nd else [])
            )
            for rv in raw_vs:
                if isinstance(rv, str) and rv.strip():
                    vals.append(rv.strip())
                elif type(rv) is int:
                    vals.append(str(rv))
                elif rv is not None:
                    saw_invalid = True
        if saw_invalid or len(set(vals)) > 1:
            return False, None
        if vals:
            return True, (canon_tag, vals[0])
    return True, None


def _has_direct_mu_map_on_node(nd: dict[str, Any]) -> bool:
    nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
    for mu_k in ("modelUsage", "model_usage"):
        if isinstance(nd_dups.get(mu_k), list):
            if any(isinstance(x, dict) and bool(x) for x in nd_dups[mu_k]):
                return True
        elif isinstance(nd.get(mu_k), dict) and bool(nd.get(mu_k)):
            return True
    oc_raw = nd.get("_opencode_mu_raw")
    if isinstance(oc_raw, dict) and oc_raw is not nd and _has_direct_mu_map_on_node(oc_raw):
        return True
    return False


def _resolve_mu_list_elem_step_key(nd: dict[str, Any]) -> tuple[bool, tuple[str, str] | None]:
    """Resolve list-element step identity, piercing transparent anonymous wrappers around a unique named step."""
    ok_loc, k_loc = _extract_mu_list_elem_step_key(nd)
    if not ok_loc or k_loc is not None:
        return ok_loc, k_loc
    if _has_direct_mu_map_on_node(nd):
        return True, None
    found_keys: set[tuple[str, str]] = set()
    saw_unkeyed_mu = False
    saw_invalid = False

    def _walk_wrap(cur: dict[str, Any], d: int) -> None:
        nonlocal saw_unkeyed_mu, saw_invalid
        if d > 16 or saw_invalid or saw_unkeyed_mu or len(found_keys) > 1:
            return
        if d > 0:
            if _is_ignorable_nested_child(cur):
                return
            ok_c, k_c = _extract_mu_list_elem_step_key(cur)
            if not ok_c:
                saw_invalid = True
                return
            if k_c is not None:
                found_keys.add(k_c)
                return
            if _has_direct_mu_map_on_node(cur):
                saw_unkeyed_mu = True
                return
        c_dups = cur.get("_json_dup_keys") if isinstance(cur.get("_json_dup_keys"), dict) else {}
        for nk in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
            raw_subs = (
                list(c_dups[nk])
                if isinstance(c_dups.get(nk), list)
                else ([cur.get(nk)] if nk in cur else [])
            )
            for rs in raw_subs:
                if not isinstance(rs, (dict, list)):
                    continue
                sub_ds, sub_ovf = _iter_nested_container_dicts(rs)
                if sub_ovf:
                    saw_invalid = True
                    return
                for sd in sub_ds:
                    _walk_wrap(sd, d + 1)

    _walk_wrap(nd, 0)
    if saw_invalid:
        return False, None
    if not saw_unkeyed_mu and len(found_keys) == 1:
        return True, next(iter(found_keys))
    return True, None


def extract_per_model_usage_entries(
    event: dict[str, Any],
    *,
    recursive: bool = True,
) -> tuple[bool, list[list[tuple[float, float, int, int, int, int]]], bool]:
    """Extract per-candidate lists of per-model ``(cost_usd, step_cost_usd, in_tok, out_tok, cache_read, cache_create)`` tuples.

    Same-dict / single-dict-wrapper mirrors produce separate candidate lists (reconciled via ``max``),
    whereas sibling elements inside ``list`` containers combine additively across distinct step keys / slots.
    """
    had_conflict = False

    def _max_cost_from_mv(mv_d: dict[str, Any]) -> tuple[bool, float, float]:
        nonlocal had_conflict
        mv_dups = mv_d.get("_json_dup_keys")
        if mv_d.get("_json_dup_conflict"):
            had_conflict = True
        best = 0.0
        best_step = 0.0
        hit = False
        for ck in ("costUSD", "cost_usd", "total_cost_usd", "step_cost_usd", "cost"):
            vals = (
                list(mv_dups[ck])
                if isinstance(mv_dups, dict) and isinstance(mv_dups.get(ck), list)
                else ([mv_d[ck]] if ck in mv_d else [])
            )
            if isinstance(mv_dups, dict) and ck in mv_dups:
                had_conflict = True
            for cv in vals:
                ok_c, c_fl = safe_nonneg_cost_usd(cv)
                if ok_c:
                    if c_fl > 0.0:
                        best = max(best, c_fl)
                        if ck == "step_cost_usd":
                            best_step = max(best_step, c_fl)
                        hit = True
                elif c_fl > 0.0:
                    best = max(best, c_fl)
                    if ck == "step_cost_usd":
                        best_step = max(best_step, c_fl)
                    hit = True
                    had_conflict = True
                elif cv is not None:
                    had_conflict = True
        return hit, best, best_step

    def _max_int_from_mv(mv_d: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, int]:
        nonlocal had_conflict
        mv_dups = mv_d.get("_json_dup_keys")
        best_i = 0
        hit_i = False
        for ik in keys:
            vals = (
                list(mv_dups[ik])
                if isinstance(mv_dups, dict) and isinstance(mv_dups.get(ik), list)
                else ([mv_d[ik]] if ik in mv_d else [])
            )
            if isinstance(mv_dups, dict) and ik in mv_dups:
                had_conflict = True
            for iv in vals:
                ok_i, i_fl = safe_nonneg_token_int(iv)
                if ok_i:
                    if i_fl > 0:
                        best_i = max(best_i, i_fl)
                        hit_i = True
                elif i_fl > 0:
                    best_i = max(best_i, i_fl)
                    hit_i = True
                    had_conflict = True
                elif iv is not None:
                    had_conflict = True
        return hit_i, best_i

    def _parse_single_mu_map(mu: Any) -> list[tuple[float, float, int, int, int, int]] | None:
        nonlocal had_conflict
        if not isinstance(mu, dict):
            if mu is not None:
                had_conflict = True
            return None
        if mu.get("_json_dup_conflict"):
            had_conflict = True
        mu_dups = mu.get("_json_dup_keys")
        per_models: list[tuple[float, float, int, int, int, int]] = []
        c_found = False
        for mk in mu:
            if mk in _INTERNAL_DUP_META_KEYS:
                continue
            if isinstance(mu_dups, dict) and isinstance(mu_dups.get(mk), list):
                had_conflict = True
                mv_cands = [d for d in mu_dups[mk] if isinstance(d, dict)]
                if len(mv_cands) != len(mu_dups[mk]):
                    had_conflict = True
            elif isinstance(mu.get(mk), dict):
                mv_cands = [mu[mk]]
            else:
                had_conflict = True
                continue
            m_cost = 0.0
            m_step_cost = 0.0
            m_in = 0
            m_out = 0
            m_cr = 0
            m_cc = 0
            m_hit = False
            for mv in mv_cands:
                hc, vc, vsc = _max_cost_from_mv(mv)
                hi, vi = _max_int_from_mv(mv, ("inputTokens", "input_tokens"))
                ho, vo = _max_int_from_mv(mv, ("outputTokens", "output_tokens"))
                hr, vr = _max_int_from_mv(mv, ("cacheReadInputTokens", "cache_read_input_tokens"))
                hx, vx = _max_int_from_mv(mv, ("cacheCreationInputTokens", "cache_creation_input_tokens"))
                if hc or hi or ho or hr or hx:
                    c_found = True
                    m_hit = True
                m_cost = max(m_cost, vc)
                m_step_cost = max(m_step_cost, vsc)
                m_in = max(m_in, vi)
                m_out = max(m_out, vo)
                m_cr = max(m_cr, vr)
                m_cc = max(m_cc, vx)
            if m_hit:
                per_models.append((m_cost, m_step_cost, m_in, m_out, m_cr, m_cc))
        return per_models if c_found else None

    def _select_extremal_mu_reps(
        cands_lst: list[list[tuple[float, float, int, int, int, int]]],
    ) -> list[list[tuple[float, float, int, int, int, int]]]:
        if len(cands_lst) <= 8:
            return cands_lst
        key_fns = (
            lambda lst: sum(t[0] for t in lst),
            lambda lst: sum(t[1] for t in lst),
            lambda lst: sum(t[2] + t[3] + t[4] + t[5] for t in lst),
            lambda lst: sum(t[2] + t[4] + t[5] for t in lst),
            lambda lst: sum(t[2] + t[5] for t in lst),
            lambda lst: sum(t[3] for t in lst),
            lambda lst: sum(t[2] for t in lst),
            lambda lst: sum(t[4] for t in lst),
            lambda lst: sum(t[5] for t in lst),
            lambda lst: sum(max(t[0], 1e-6 * (3.0 * (t[2] + t[5]) + 15.0 * t[3] + 0.3 * t[4])) for t in lst),
            lambda lst: sum(max(t[0], 1e-6 * (15.0 * (t[2] + t[5]) + 75.0 * t[3] + 1.5 * t[4])) for t in lst),
        )
        chosen: list[list[tuple[float, float, int, int, int, int]]] = []
        seen_ids: set[int] = set()
        for kf in key_fns:
            best_l = max(cands_lst, key=kf)
            if id(best_l) not in seen_ids:
                seen_ids.add(id(best_l))
                chosen.append(best_l)
        return chosen

    def _combine_additive_group_cands(
        groups: list[list[list[tuple[float, float, int, int, int, int]]]],
    ) -> list[list[tuple[float, float, int, int, int, int]]]:
        nonlocal had_conflict
        non_empty = [g for g in groups if g]
        if not non_empty:
            return []
        acc: list[list[tuple[float, float, int, int, int, int]]] = [[]]
        for g_cands in non_empty:
            if len(g_cands) > 1:
                distinct_sigs = {
                    (
                        round(sum(t[0] for t in gl), 12),
                        round(sum(t[1] for t in gl), 12),
                        sum(t[2] for t in gl),
                        sum(t[3] for t in gl),
                        sum(t[4] for t in gl),
                        sum(t[5] for t in gl),
                    )
                    for gl in g_cands
                }
                if len(distinct_sigs) > 1:
                    had_conflict = True
            if len(acc) * len(g_cands) <= 32:
                acc = [prev + gc for prev in acc for gc in g_cands]
            else:
                acc_reps = _select_extremal_mu_reps(acc)
                g_reps = _select_extremal_mu_reps(g_cands)
                acc = _select_extremal_mu_reps([prev + gc for prev in acc_reps for gc in g_reps])
        return [lst for lst in acc if lst]

    def _iter_indexed_list_dicts(
        raw_lst: list[Any], *, max_ldepth: int = 4
    ) -> list[tuple[str, dict[str, Any]]]:
        nonlocal had_conflict
        out_l: list[tuple[str, dict[str, Any]]] = []

        def _walk_l(cur_l: Any, pfx_l: str, ld: int) -> None:
            nonlocal had_conflict
            if isinstance(cur_l, dict):
                out_l.append((pfx_l, cur_l))
            elif isinstance(cur_l, list):
                if ld > max_ldepth:
                    had_conflict = True
                    return
                for i_l, el_l in enumerate(cur_l):
                    if isinstance(el_l, (dict, list)):
                        _walk_l(el_l, f"{pfx_l}.{i_l}" if pfx_l else str(i_l), ld + 1)

        _walk_l(raw_lst, "", 0)
        return out_l

    def _extract_node(
        nd: dict[str, Any], d: int
    ) -> list[list[tuple[float, float, int, int, int, int]]]:
        nonlocal had_conflict
        if not isinstance(nd, dict):
            return []
        if d > 16:
            had_conflict = True
            return []
        if d > 0 and _is_ignorable_nested_child(nd):
            return []
        nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
        node_cands: list[list[tuple[float, float, int, int, int, int]]] = []
        seen_mu = 0
        for mu_k in ("modelUsage", "model_usage"):
            if isinstance(nd_dups.get(mu_k), list):
                had_conflict = True
                seen_mu += 1
                for mv_raw in nd_dups[mu_k]:
                    pm = _parse_single_mu_map(mv_raw)
                    if pm:
                        node_cands.append(pm)
            elif mu_k in nd:
                seen_mu += 1
                pm = _parse_single_mu_map(nd.get(mu_k))
                if pm:
                    node_cands.append(pm)
        if seen_mu > 1:
            had_conflict = True
        oc_raw = nd.get("_opencode_mu_raw")
        if isinstance(oc_raw, dict) and oc_raw is not nd:
            node_cands.extend(_extract_node(oc_raw, d + 1))
        if recursive:
            bad_elem_seq = 0
            for nk in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
                raw_subs: list[Any] = []
                if isinstance(nd_dups.get(nk), list):
                    if len(nd_dups[nk]) > 1:
                        had_conflict = True
                    raw_subs.extend(nd_dups[nk])
                elif nk in nd:
                    raw_subs.append(nd.get(nk))
                for raw_sub in raw_subs:
                    if isinstance(raw_sub, dict):
                        node_cands.extend(_extract_node(raw_sub, d + 1))
                    elif isinstance(raw_sub, list):
                        idx_elems = _iter_indexed_list_dicts(raw_sub)
                        grouped_order: list[Any] = []
                        grouped_cands: dict[Any, list[list[tuple[float, float, int, int, int, int]]]] = {}
                        el_entries_pre: list[
                            tuple[str, list[list[tuple[float, float, int, int, int, int]]], bool, tuple[str, str] | None]
                        ] = []
                        coarse_counts_e: dict[tuple[str, str], int] = {}
                        for idx_s, el_d in idx_elems:
                            el_res = _extract_node(el_d, d + 1)
                            if not el_res:
                                continue
                            ok_ek, ek_val = _resolve_mu_list_elem_step_key(el_d)
                            if ok_ek and ek_val is not None and ek_val[0] in ("turn_id", "request_id", "message_id"):
                                coarse_counts_e[ek_val] = coarse_counts_e.get(ek_val, 0) + 1
                            el_entries_pre.append((idx_s, el_res, ok_ek, ek_val))
                        for idx_s, el_res, ok_ek, ek_val in el_entries_pre:
                            if not ok_ek:
                                had_conflict = True
                                bad_elem_seq += 1
                                g_key: Any = ("bad_step", bad_elem_seq)
                            elif ek_val is not None:
                                if coarse_counts_e.get(ek_val, 0) >= 2:
                                    g_key = ("dup_coarse_slot", idx_s, ek_val)
                                else:
                                    g_key = ("step", ek_val)
                            else:
                                g_key = ("slot", idx_s)
                            if g_key not in grouped_cands:
                                grouped_order.append(g_key)
                                grouped_cands[g_key] = []
                            grouped_cands[g_key].extend(el_res)
                        if grouped_order:
                            node_cands.extend(
                                _combine_additive_group_cands([grouped_cands[gk] for gk in grouped_order])
                            )
        return node_cands

    cand_entries = _extract_node(event, 0) if isinstance(event, dict) else []
    return bool(cand_entries), cand_entries, had_conflict


def price_model_usage_floor(
    event: dict[str, Any],
    token_cost_fn: Any,
    *,
    recursive: bool = True,
    include_explicit_cost: bool = True,
) -> tuple[bool, float, float, bool]:
    """Compute exact order-independent supremum (found, total_usd, step_usd, had_conflict) over ``modelUsage`` trees.

    Dict mirrors/duplicate keys reduce via ``max``; distinct list elements/steps reduce via additive ``sum`` of
    per-slot ``max`` directly under ``token_cost_fn(m_in, m_out, m_cr, m_cc)``, avoiding Cartesian pruning loss.
    """
    had_conflict = False

    def _max_cost_from_mv(mv: dict[str, Any]) -> tuple[bool, float, float]:
        nonlocal had_conflict
        dups = mv.get("_json_dup_keys") if isinstance(mv.get("_json_dup_keys"), dict) else {}
        best = 0.0
        best_step = 0.0
        hit = False
        seen_vals: list[float] = []
        for ck in ("costUSD", "cost_usd", "total_cost_usd", "step_cost_usd", "cost"):
            raw_vals = dups[ck] if isinstance(dups.get(ck), list) else ([mv[ck]] if ck in mv else [])
            if isinstance(dups.get(ck), list):
                had_conflict = True
            for rv in raw_vals:
                if rv is None or isinstance(rv, (dict, list)):
                    if rv is not None:
                        had_conflict = True
                    continue
                hit = True
                ok_c, val_c = safe_nonneg_cost_usd(rv)
                if not ok_c:
                    had_conflict = True
                else:
                    seen_vals.append(val_c)
                if val_c > best:
                    best = val_c
                if ck == "step_cost_usd" and val_c > best_step:
                    best_step = val_c
        if len({round(v, 12) for v in seen_vals}) > 1:
            had_conflict = True
        return hit, best, best_step

    def _max_int_from_mv(mv: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, int]:
        nonlocal had_conflict
        dups = mv.get("_json_dup_keys") if isinstance(mv.get("_json_dup_keys"), dict) else {}
        best_i = 0
        hit_i = False
        seen_i: list[int] = []
        for tk in keys:
            raw_vals = dups[tk] if isinstance(dups.get(tk), list) else ([mv[tk]] if tk in mv else [])
            if isinstance(dups.get(tk), list):
                had_conflict = True
            for rv in raw_vals:
                if rv is None:
                    continue
                hit_i = True
                ok_i, val_i = safe_nonneg_token_int(rv)
                if not ok_i:
                    had_conflict = True
                else:
                    seen_i.append(val_i)
                if val_i > best_i:
                    best_i = val_i
        if len(set(seen_i)) > 1:
            had_conflict = True
        return hit_i, best_i

    def _price_single_mu_map(mu: Any) -> tuple[float, float, tuple[Any, ...]] | None:
        nonlocal had_conflict
        if mu is None:
            return None
        if not isinstance(mu, dict):
            had_conflict = True
            return None
        m_dups = mu.get("_json_dup_keys") if isinstance(mu.get("_json_dup_keys"), dict) else {}
        c_found = False
        tot_u = 0.0
        stp_u = 0.0
        sum_s0 = 0.0
        sum_s1 = 0.0
        sum_s2 = 0
        sum_s3 = 0
        sum_s4 = 0
        sum_s5 = 0
        for mk, mv_primary in mu.items():
            if mk in _INTERNAL_DUP_META_KEYS:
                continue
            mv_cands: list[dict[str, Any]] = []
            if isinstance(m_dups.get(mk), list):
                had_conflict = True
                for item in m_dups[mk]:
                    if isinstance(item, dict):
                        mv_cands.append(item)
                    elif item is not None:
                        had_conflict = True
            elif isinstance(mv_primary, dict):
                mv_cands.append(mv_primary)
            elif mv_primary is not None:
                had_conflict = True
            if not mv_cands:
                continue
            mk_best_leaf = 0.0
            mk_best_step = 0.0
            mk_cost = 0.0
            mk_in = 0
            mk_out = 0
            mk_cr = 0
            mk_cc = 0
            m_hit = False
            for mv in mv_cands:
                hc, vc, vsc = _max_cost_from_mv(mv)
                hi, vi = _max_int_from_mv(mv, ("inputTokens", "input_tokens"))
                ho, vo = _max_int_from_mv(mv, ("outputTokens", "output_tokens"))
                hr, vr = _max_int_from_mv(mv, ("cacheReadInputTokens", "cache_read_input_tokens"))
                hx, vx = _max_int_from_mv(mv, ("cacheCreationInputTokens", "cache_creation_input_tokens"))
                if hc or hi or ho or hr or hx:
                    c_found = True
                    m_hit = True
                tok_u = float(token_cost_fn(vi, vo, vr, vx)) if token_cost_fn is not None else 0.0
                cand_leaf_u = max(vc, tok_u) if include_explicit_cost else tok_u
                if cand_leaf_u > mk_best_leaf:
                    mk_best_leaf = cand_leaf_u
                if vsc > mk_best_step:
                    mk_best_step = vsc
                mk_cost = max(mk_cost, vc)
                mk_in = max(mk_in, vi)
                mk_out = max(mk_out, vo)
                mk_cr = max(mk_cr, vr)
                mk_cc = max(mk_cc, vx)
            if m_hit:
                tot_u = min(float(_MAX_SAFE_COST_USD), tot_u + mk_best_leaf)
                stp_u = min(float(_MAX_SAFE_COST_USD), stp_u + mk_best_step)
                sum_s0 = min(float(_MAX_SAFE_COST_USD), sum_s0 + mk_cost)
                sum_s1 = min(float(_MAX_SAFE_COST_USD), sum_s1 + mk_best_step)
                sum_s2 = min(_MAX_SAFE_TOKEN_INT, sum_s2 + mk_in)
                sum_s3 = min(_MAX_SAFE_TOKEN_INT, sum_s3 + mk_out)
                sum_s4 = min(_MAX_SAFE_TOKEN_INT, sum_s4 + mk_cr)
                sum_s5 = min(_MAX_SAFE_TOKEN_INT, sum_s5 + mk_cc)
        if not c_found:
            return None
        return (
            tot_u,
            stp_u,
            (round(sum_s0, 12), round(sum_s1, 12), sum_s2, sum_s3, sum_s4, sum_s5),
        )

    def _iter_indexed_list_dicts(raw_lst: list[Any], *, max_ldepth: int = 4) -> list[tuple[str, dict[str, Any]]]:
        nonlocal had_conflict
        out_l: list[tuple[str, dict[str, Any]]] = []

        def _walk_l(cur_l: Any, pfx_l: str, ld: int) -> None:
            nonlocal had_conflict
            if isinstance(cur_l, dict):
                out_l.append((pfx_l, cur_l))
            elif isinstance(cur_l, list):
                if ld > max_ldepth:
                    had_conflict = True
                    return
                for i_l, el_l in enumerate(cur_l):
                    if isinstance(el_l, (dict, list)):
                        _walk_l(el_l, f"{pfx_l}.{i_l}" if pfx_l else str(i_l), ld + 1)

        _walk_l(raw_lst, "", 0)
        return out_l

    # Each candidate summary is (total_priced_usd, step_cost_usd, sig_tuple)
    def _eval_tree(nd: dict[str, Any], d: int) -> list[tuple[float, float, tuple[Any, ...]]]:
        nonlocal had_conflict
        if not isinstance(nd, dict):
            return []
        if d > 16:
            had_conflict = True
            return []
        if d > 0 and _is_ignorable_nested_child(nd):
            return []
        nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
        node_vals: list[tuple[float, float, tuple[Any, ...]]] = []
        seen_mu = 0
        for mu_k in ("modelUsage", "model_usage"):
            if isinstance(nd_dups.get(mu_k), list):
                had_conflict = True
                seen_mu += 1
                for mv_raw in nd_dups[mu_k]:
                    priced_m = _price_single_mu_map(mv_raw)
                    if priced_m is not None:
                        node_vals.append(priced_m)
            elif mu_k in nd:
                seen_mu += 1
                priced_m = _price_single_mu_map(nd.get(mu_k))
                if priced_m is not None:
                    node_vals.append(priced_m)
        if seen_mu > 1:
            had_conflict = True
        oc_raw = nd.get("_opencode_mu_raw")
        if isinstance(oc_raw, dict) and oc_raw is not nd:
            node_vals.extend(_eval_tree(oc_raw, d + 1))
        if recursive:
            bad_elem_seq = 0
            for nk in _EXPLICIT_USD_NESTED_CONTAINER_KEYS:
                raw_subs: list[Any] = []
                if isinstance(nd_dups.get(nk), list):
                    if len(nd_dups[nk]) > 1:
                        had_conflict = True
                    raw_subs.extend(nd_dups[nk])
                elif nk in nd:
                    raw_subs.append(nd.get(nk))
                for raw_sub in raw_subs:
                    if isinstance(raw_sub, dict):
                        node_vals.extend(_eval_tree(raw_sub, d + 1))
                    elif isinstance(raw_sub, list):
                        idx_elems = _iter_indexed_list_dicts(raw_sub)
                        grouped_order: list[Any] = []
                        grouped_vals: dict[Any, list[tuple[float, float, tuple[Any, ...]]]] = {}
                        el_vals_pre: list[
                            tuple[str, list[tuple[float, float, tuple[Any, ...]]], bool, tuple[str, str] | None]
                        ] = []
                        coarse_counts_p: dict[tuple[str, str], int] = {}
                        for idx_s, el_d in idx_elems:
                            el_res = _eval_tree(el_d, d + 1)
                            if not el_res:
                                continue
                            ok_ek, ek_val = _resolve_mu_list_elem_step_key(el_d)
                            if ok_ek and ek_val is not None and ek_val[0] in ("turn_id", "request_id", "message_id"):
                                coarse_counts_p[ek_val] = coarse_counts_p.get(ek_val, 0) + 1
                            el_vals_pre.append((idx_s, el_res, ok_ek, ek_val))
                        for idx_s, el_res, ok_ek, ek_val in el_vals_pre:
                            if not ok_ek:
                                had_conflict = True
                                bad_elem_seq += 1
                                g_key: Any = ("bad_step", bad_elem_seq)
                            elif ek_val is not None:
                                if coarse_counts_p.get(ek_val, 0) >= 2:
                                    g_key = ("dup_coarse_slot", idx_s, ek_val)
                                else:
                                    g_key = ("step", ek_val)
                            else:
                                g_key = ("slot", idx_s)
                            if g_key not in grouped_vals:
                                grouped_order.append(g_key)
                                grouped_vals[g_key] = []
                            grouped_vals[g_key].extend(el_res)
                        if grouped_order:
                            sum_tot = 0.0
                            sum_stp = 0.0
                            sum_s0 = 0.0
                            sum_s1 = 0.0
                            sum_s2 = 0
                            sum_s3 = 0
                            sum_s4 = 0
                            sum_s5 = 0
                            for gk in grouped_order:
                                g_list = grouped_vals[gk]
                                if len({gv[2] for gv in g_list}) > 1:
                                    had_conflict = True
                                sum_tot = min(float(_MAX_SAFE_COST_USD), sum_tot + max(gv[0] for gv in g_list))
                                sum_stp = min(float(_MAX_SAFE_COST_USD), sum_stp + max(gv[1] for gv in g_list))
                                sum_s0 = min(float(_MAX_SAFE_COST_USD), sum_s0 + max(gv[2][0] for gv in g_list))
                                sum_s1 = min(float(_MAX_SAFE_COST_USD), sum_s1 + max(gv[2][1] for gv in g_list))
                                sum_s2 = min(_MAX_SAFE_TOKEN_INT, sum_s2 + max(gv[2][2] for gv in g_list))
                                sum_s3 = min(_MAX_SAFE_TOKEN_INT, sum_s3 + max(gv[2][3] for gv in g_list))
                                sum_s4 = min(_MAX_SAFE_TOKEN_INT, sum_s4 + max(gv[2][4] for gv in g_list))
                                sum_s5 = min(_MAX_SAFE_TOKEN_INT, sum_s5 + max(gv[2][5] for gv in g_list))
                            node_vals.append(
                                (
                                    sum_tot,
                                    sum_stp,
                                    (round(sum_s0, 12), round(sum_s1, 12), sum_s2, sum_s3, sum_s4, sum_s5),
                                )
                            )
        return node_vals

    res_vals = _eval_tree(event, 0) if isinstance(event, dict) else []
    if not res_vals:
        return False, 0.0, 0.0, had_conflict
    return (
        True,
        max(rv[0] for rv in res_vals),
        max(rv[1] for rv in res_vals),
        had_conflict,
    )


def extract_model_usage_floor(
    event: dict[str, Any],
    *,
    recursive: bool = True,
) -> tuple[bool, float, int, int, int, int, bool]:
    """Extract exact order-independent lower-bound cost, tokens, and duplicate-conflict flag from ``modelUsage`` maps."""
    found, max_cost, _stp, had_conflict = price_model_usage_floor(
        event, lambda _i, _o, _r, _x: 0.0, recursive=recursive, include_explicit_cost=True
    )
    if not found:
        return False, 0.0, 0, 0, 0, 0, had_conflict
    _, max_in_f, _, _ = price_model_usage_floor(
        event, lambda i, _o, _r, _x: float(i), recursive=recursive, include_explicit_cost=False
    )
    _, max_out_f, _, _ = price_model_usage_floor(
        event, lambda _i, o, _r, _x: float(o), recursive=recursive, include_explicit_cost=False
    )
    _, max_cr_f, _, _ = price_model_usage_floor(
        event, lambda _i, _o, r, _x: float(r), recursive=recursive, include_explicit_cost=False
    )
    _, max_cc_f, _, _ = price_model_usage_floor(
        event, lambda _i, _o, _r, x: float(x), recursive=recursive, include_explicit_cost=False
    )
    return (
        found,
        max_cost,
        min(_MAX_SAFE_TOKEN_INT, int(round(max_in_f))),
        min(_MAX_SAFE_TOKEN_INT, int(round(max_out_f))),
        min(_MAX_SAFE_TOKEN_INT, int(round(max_cr_f))),
        min(_MAX_SAFE_TOKEN_INT, int(round(max_cc_f))),
        had_conflict,
    )


def event_carries_billing_fields(event: dict[str, Any], _depth: int = 0) -> bool:
    """Return True when an event record carries any structured usage or explicit cost field."""
    if _depth == 0 and extract_nested_explicit_usd_floor(event)[0]:
        return True
    if _depth > 0 and _is_ignorable_nested_child(event):
        return False
    direct_keys = ("usage", "total_cost_usd", "cost_usd", "costUSD", "step_cost_usd", "cost", "tokens", "billing")
    if any(k in event for k in direct_keys):
        return True
    dups = event.get("_json_dup_keys")
    if isinstance(dups, dict) and any(k in dups for k in direct_keys):
        return True
    if extract_model_usage_floor(event)[0]:
        return True
    if _depth < 16:
        for nk in _NESTED_SCOPE_WRAPPERS:
            sub_v = event.get(nk)
            if isinstance(sub_v, dict) and event_carries_billing_fields(sub_v, _depth + 1):
                return True
            if isinstance(dups, dict) and isinstance(dups.get(nk), list):
                for sub_d in dups[nk]:
                    if isinstance(sub_d, dict) and event_carries_billing_fields(sub_d, _depth + 1):
                        return True
        for lk in _NESTED_LIST_WRAPPERS:
            list_cands: list[Any] = []
            if isinstance(dups, dict) and isinstance(dups.get(lk), list):
                for l_alt in dups[lk]:
                    if isinstance(l_alt, list):
                        list_cands.extend(l_alt)
            elif isinstance(event.get(lk), list):
                list_cands.extend(event[lk])
            for elem in list_cands:
                if isinstance(elem, dict) and event_carries_billing_fields(elem, _depth + 1):
                    return True
    return False


def split_jsonl_lines(text: str) -> list[str]:
    """Split JSONL/NDJSON strictly on CR/LF boundaries without splitting U+2028/U+2029/U+0085 inside JSON strings."""
    if not text:
        return []
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


_FAILURE_STATUS_SET: frozenset[str] = frozenset(
    {
        "failed",
        "failure",
        "error",
        "errored",
        "cancelled",
        "canceled",
        "aborted",
        "incomplete",
        "timed_out",
        "timeout",
        "rejected",
    }
)


_NESTED_FAILURE_TYPE_SET: frozenset[str] = frozenset(
    {
        "error",
        "err",
        "failed",
        "failure",
        "fatal",
        "exception",
        "turn.failed",
        "turn_failed",
        "response.failed",
        "response_failed",
        "item.failed",
        "item_failed",
        "step_error",
        "step-error",
        "step.failed",
        "cancelled",
        "canceled",
        "aborted",
        "timed_out",
        "timeout",
        "rejected",
    }
)


_RECOVERABLE_TOOL_ITEM_TYPES: frozenset[str] = frozenset(
    {
        "command_execution",
        "mcp_tool_call",
        "collab_tool_call",
        "tool",
        "tool_call",
        "tool_use",
        "tool_result",
        "tool-invocation",
        "tool-result",
        "function_call",
        "function_call_output",
        "web_search",
        "file_change",
    }
)

def is_failure_event_kind(kind: Any) -> bool:
    return isinstance(kind, str) and kind.strip().lower() in _NESTED_FAILURE_TYPE_SET


def is_terminal_or_failure_cli_event(protocol: str, kind: Any, event: dict[str, Any]) -> bool:
    if not (kind is None or type(kind) is str):
        return True
    if is_failure_event_kind(kind) or _is_terminal_cli_kind(kind):
        return True
    dups = event.get("_json_dup_keys")
    if isinstance(dups, dict):
        for tk in ("type", "event"):
            t_cands = dups.get(tk)
            if isinstance(t_cands, list):
                for c in t_cands:
                    if tk == "type" and not (c is None or type(c) is str):
                        return True
                    if tk == "event" and not (c is None or isinstance(c, (str, dict))):
                        return True
                    if isinstance(c, dict) and inspect_error_and_status_flags(
                        c, check_nested_type=True, allow_recoverable_tool_items=False
                    )[0]:
                        return True
                    if is_failure_event_kind(c) or _is_terminal_cli_kind(c):
                        return True
    if kind is None and not any(x in event for x in ("role", "tool_call_id")):
        return True
    return False


def _is_recoverable_tool_item(rec: dict[str, Any]) -> bool:
    t = rec.get("type")
    if type(t) is not str:
        return False
    dups = rec.get("_json_dup_keys")
    if isinstance(dups, dict) and any(
        k in dups for k in ("type", "event", "is_error", "status", "error", "errors")
    ):
        return False
    if "event" in rec and rec["event"] is not None:
        ev_v = rec["event"]
        if type(ev_v) is str:
            if is_failure_event_kind(ev_v):
                return False
        elif isinstance(ev_v, dict):
            if inspect_error_and_status_flags(
                ev_v, check_nested_type=True, allow_recoverable_tool_items=False
            )[0]:
                return False
        else:
            return False
    return t.strip().lower() in _RECOVERABLE_TOOL_ITEM_TYPES


def inspect_error_and_status_flags(
    rec: Any,
    *,
    agy_strict_status: bool = False,
    check_nested_type: bool = False,
    allow_recoverable_tool_items: bool = False,
    _depth: int = 0,
) -> tuple[bool, bool]:
    if not isinstance(rec, dict):
        return False, False
    if _depth > _MAX_ERROR_INSPECT_DEPTH:
        return True, True
    has_err = False
    bad_schema = False
    rec_dups = rec.get("_json_dup_keys")
    if isinstance(rec_dups, dict) and any(k in rec_dups for k in ("is_error", "status", "error", "errors")):
        has_err = True
        bad_schema = True
    if "errors" in rec and rec["errors"] is not None:
        if not isinstance(rec["errors"], (list, dict)):
            has_err = True
            bad_schema = True
    if check_nested_type or _depth > 0:
        if isinstance(rec_dups, dict) and any(k in rec_dups for k in ("type", "event")):
            has_err = True
            bad_schema = True
    if "type" in rec and rec["type"] is not None:
        tv = rec["type"]
        if type(tv) is not str:
            has_err = True
            bad_schema = True
        elif tv.strip().lower() in _NESTED_FAILURE_TYPE_SET:
            has_err = True
    if "event" in rec and rec["event"] is not None:
        ev_v = rec["event"]
        if type(ev_v) is str:
            if ev_v.strip().lower() in _NESTED_FAILURE_TYPE_SET:
                has_err = True
        elif not isinstance(ev_v, dict):
            has_err = True
            bad_schema = True
    if "is_error" in rec:
        iev = rec["is_error"]
        if type(iev) is not bool:
            has_err = True
            bad_schema = True
    status_val = rec.get("status") if "status" in rec else None
    status_err = False
    if status_val is not None:
        if type(status_val) is int:
            if 100 <= status_val <= 599:
                if status_val >= 400:
                    status_err = True
            else:
                has_err = True
                bad_schema = True
        elif type(status_val) is not str:
            has_err = True
            bad_schema = True
        else:
            st_low = status_val.strip().lower()
            if st_low.isascii() and st_low.isdigit():
                if len(st_low) <= 6:
                    st_int = int(st_low)
                    if 100 <= st_int <= 599:
                        if st_int >= 400:
                            status_err = True
                    else:
                        has_err = True
                        bad_schema = True
                else:
                    has_err = True
                    bad_schema = True
            elif agy_strict_status and _depth == 0:
                if st_low not in ("", "success", "ok", "completed", "done"):
                    status_err = True
            elif agy_strict_status and check_nested_type and _depth <= 1:
                if st_low not in ("", "success", "ok", "completed", "done"):
                    status_err = True
            elif st_low in _FAILURE_STATUS_SET:
                status_err = True
    if (
        allow_recoverable_tool_items
        and (_depth > 0 or check_nested_type)
        and not bad_schema
        and _is_recoverable_tool_item(rec)
    ):
        return False, False
    if "is_error" in rec and rec["is_error"] is True:
        has_err = True
    if status_err:
        has_err = True
    if "error" in rec and rec["error"] is not None and rec["error"] is not False:
        has_err = True
    if (
        "errors" in rec
        and isinstance(rec["errors"], (list, dict))
        and len(rec["errors"]) > 0
    ):
        has_err = True
    if _record_has_http_failure_status(rec, allow_recoverable_tool_items=allow_recoverable_tool_items):
        has_err = True
    if not (has_err and bad_schema):
        def _inspect_seq(seq: list[Any], next_d: int) -> None:
            nonlocal has_err, bad_schema
            if next_d > _MAX_ERROR_INSPECT_DEPTH:
                has_err = True
                bad_schema = True
                return
            for el in seq:
                if isinstance(el, dict):
                    c_err, c_bad = inspect_error_and_status_flags(
                        el,
                        check_nested_type=True,
                        allow_recoverable_tool_items=allow_recoverable_tool_items,
                        _depth=next_d,
                    )
                    has_err = has_err or c_err
                    bad_schema = bad_schema or c_bad
                elif isinstance(el, list):
                    _inspect_seq(el, next_d + 1)
                if has_err and bad_schema:
                    break

        for raw_k in rec:
            if raw_k in _INTERNAL_DUP_META_KEYS:
                continue
            if _norm_err_key(raw_k) not in _RECURSIVE_ERROR_SUBCONTAINER_NORM_KEYS:
                continue
            sub_cands: list[Any] = [rec[raw_k]]
            if isinstance(rec_dups, dict) and isinstance(rec_dups.get(raw_k), list):
                sub_cands.extend(rec_dups[raw_k])
            for sub_v in sub_cands:
                if isinstance(sub_v, dict):
                    c_err, c_bad = inspect_error_and_status_flags(
                        sub_v,
                        check_nested_type=True,
                        allow_recoverable_tool_items=allow_recoverable_tool_items,
                        _depth=_depth + 1,
                    )
                    has_err = has_err or c_err
                    bad_schema = bad_schema or c_bad
                elif isinstance(sub_v, list):
                    _inspect_seq(sub_v, _depth + 1)
                if has_err and bad_schema:
                    break
            if has_err and bad_schema:
                break
    return has_err, bad_schema


def decode(protocol: str, text: str) -> Reply:
    reply = Reply()
    try:
        obj = loads_billing_json(text)
        records = obj if isinstance(obj, list) else [obj]
    except ValueError:
        records = []
        for line in split_jsonl_lines(text):
            if line.strip().startswith("{"):
                try:
                    records.append(loads_billing_json(line))
                except ValueError:
                    reply.incomplete = True
    parts: dict[Any, dict] = {}
    anon_idx = 0
    messages: list[str] = []
    explicit_stream_sessions: set[str] = set()
    billing_session_scopes: set[Any] = set()
    raw_explicit_billing_scopes: set[Any] = set()
    ambient_sess: Any = None
    cdx_anon_epoch: dict[Any, int] = {}
    cdx_anon_done: dict[Any, bool] = {}
    cdx_open_tids_by_sess: dict[Any, dict[Any, None]] = {}
    cdx_completed_tids_by_sess: dict[Any, set[str]] = {}
    cdx_anon_bound_tids: set[tuple[Any, str]] = set()
    cdx_explicit_done_tids: set[tuple[Any, str]] = set()
    cdx_last_anon_bound_tid: dict[Any, str | None] = {}
    cdx_seen_unbound_anon_sess: set[Any] = set()
    cdx_seen_explicit_sess: set[Any] = set()
    cdx_req_tracker = CodexTurnRequestTracker()
    saw_conflicting_event_type = False
    for event in records:
        if not isinstance(event, dict):
            continue
        if event.get("_json_dup_conflict"):
            reply.incomplete = True
        ev_dups_top = event.get("_json_dup_keys")
        if isinstance(ev_dups_top, dict) and (
            any(
                k in ev_dups_top
                for k in (
                    "type",
                    "event",
                    "message",
                    "result",
                    "response",
                    "output",
                    "role",
                    "content",
                    "is_error",
                    "status",
                    "error",
                )
            )
            or (protocol == "opencode" and "part" in ev_dups_top)
            or (protocol == "codex" and "item" in ev_dups_top)
        ):
            saw_conflicting_event_type = True
            reply.incomplete = True
        kind = resolve_protocol_event_kind(protocol, event)
        if protocol == "agy":
            call = event.get("tool_call") or event.get("tool")
            raw_agy_kind = str(event.get("type") if "type" in event else event.get("event") or "").strip()
            if kind in ("tool_call", "tool", "tool_use") or raw_agy_kind in ("tool_call", "tool", "tool_use"):
                name = call.get("name") if isinstance(call, dict) else event.get("name") or call
                reply.board_seen |= name in ("read_board", "swarm_wait", "write_board")
                reply.delegation_seen |= reply.board_seen or name == "spawn_agent"
            if (kind in ("result", "complete", "done") or is_failure_event_kind(kind)) and isinstance(
                event.get("result"), dict
            ):
                # Only the native terminal/error envelope is a source of usage.
                was_agy_err_kind = is_failure_event_kind(kind)
                result = event["result"]
                res_dups = result.get("_json_dup_keys")
                if isinstance(res_dups, dict) and any(
                    k in res_dups for k in ("type", "status", "is_error", "error", "response", "result", "output")
                ):
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                agy_ev_err, agy_ev_bad = inspect_error_and_status_flags(event, agy_strict_status=True)
                agy_res_err, agy_res_bad = inspect_error_and_status_flags(
                    result, agy_strict_status=True, check_nested_type=True
                )
                if agy_ev_bad or agy_res_bad:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                agy_is_err = was_agy_err_kind or agy_ev_err or agy_res_err
                if agy_is_err:
                    reply.incomplete = True
                    _assign_reply_failure(reply, event, result, include_result_fields=True)
                event = flatten_agy_result_envelope(event, result)
                if event.get("_json_dup_conflict"):
                    reply.incomplete = True
                ev_dups_flat = event.get("_json_dup_keys")
                if isinstance(ev_dups_flat, dict) and "type" in ev_dups_flat:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                kind = "error" if agy_is_err else "result"
        if kind in ("debug", "log", "progress", "tool", "tool_result"):
            continue
        raw_part_for_sess = event.get("part") if isinstance(event.get("part"), dict) else None
        ev_sess_ok, ev_sess_val = resolve_event_session_scope(event, part=raw_part_for_sess)
        if not ev_sess_ok:
            reply.incomplete = True
            anon_idx += 1
            ambient_sess = ("bad_ambient", anon_idx)
        elif ev_sess_val is not None:
            if kind != _INTERNAL_BILLING_NOTICE_KIND:
                explicit_stream_sessions.add(ev_sess_val)
            ambient_sess = ev_sess_val
        if kind == _INTERNAL_BILLING_NOTICE_KIND:
            _bn_found, bn_ok, bn_usd = extract_nested_explicit_usd_floor(event)
            if not bn_ok:
                reply.incomplete = True
            if bn_usd > reply.notice_usd_floor:
                reply.notice_usd_floor = bn_usd
            eff_bn_sess = ev_sess_val if (ev_sess_ok and ev_sess_val is not None) else ambient_sess
            reply.notice_events.append(
                {**event, "_notice_ambient_sess": eff_bn_sess, "_notice_sess_ok": ev_sess_ok}
            )
            continue
        if _is_codex_nonfatal_config_warning(protocol, kind, event):
            continue
        # A failed result can still identify the actual model and carry a bill.
        ev_type_dups = (
            event["_json_dup_keys"]["type"]
            if (isinstance(event.get("_json_dup_keys"), dict) and isinstance(event["_json_dup_keys"].get("type"), list))
            else ()
        )
        allow_recov_tools = not is_terminal_or_failure_cli_event(protocol, kind, event)
        ev_flag_err, ev_flag_bad = inspect_error_and_status_flags(
            event, allow_recoverable_tool_items=allow_recov_tools
        )
        if ev_flag_bad:
            saw_conflicting_event_type = True
            reply.incomplete = True
        failed = (
            is_failure_event_kind(kind)
            or any(is_failure_event_kind(t) for t in ev_type_dups)
            or ev_flag_err
        )
        if failed:
            reply.incomplete = True
            _assign_reply_failure(reply, event, include_result_fields=True)
        if kind in ("thread.started", "session.started", "system", "result"):
            reply.session = str(
                event.get("thread_id") or event.get("session_id") or reply.session
            )
        if kind in (
            "system",
            "result",
            "session.started",
            "turn.completed",
            "error",
            "turn.failed",
            "complete",
            "done",
            "thread.started",
            None,
        ):
            if isinstance(event.get("model"), str):
                reply.models.add(event["model"])
            ev_dup_keys = event.get("_json_dup_keys")
            if isinstance(ev_dup_keys, dict) and "model" in ev_dup_keys:
                reply.models.update(m for m in ev_dup_keys["model"] if isinstance(m, str) and m)
        if protocol == "claude":
            for mu_m in collect_raw_model_usage_maps(event)[0]:
                if isinstance(mu_m, dict):
                    reply.models.update(
                        k
                        for k in mu_m
                        if isinstance(k, str) and k and k not in _INTERNAL_DUP_META_KEYS
                    )
        if protocol == "codex":
            item = event.get("item")
            cdx_item_err = False
            if (
                isinstance(item, dict)
                and isinstance(item.get("_json_dup_keys"), dict)
                and any(k in item["_json_dup_keys"] for k in ("type", "status", "error", "is_error", "text", "tool"))
            ) or (isinstance(ev_dups_top, dict) and "item" in ev_dups_top):
                saw_conflicting_event_type = True
                reply.incomplete = True
            if isinstance(item, dict):
                cdx_item_err, cdx_item_bad = inspect_error_and_status_flags(
                    item, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                )
                if cdx_item_bad:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                if cdx_item_err:
                    reply.incomplete = True
                    _assign_reply_failure(reply, event, item, include_result_fields=True)
            if (kind == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "collab_tool_call" and item.get("tool") == "spawn_agent"
                    and item.get("status") == "completed"):
                reply.delegation_seen = True
                ids = item.get("receiver_thread_ids")
                if isinstance(ids, list):
                    reply.children.update(x for x in ids if isinstance(x, str) and x)
            if (
                kind == "item.completed"
                and isinstance(item, dict)
                and item.get("type") == "agent_message"
            ):
                raw_cdx_txt = item.get("text", "")
                if type(raw_cdx_txt) is not str:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                else:
                    reply.output = raw_cdx_txt
            cdx_s_ok, cdx_s_val = resolve_event_session_scope(event)
            eff_cdx_ok = cdx_s_ok and not (
                cdx_s_val is None and isinstance(ambient_sess, tuple) and ambient_sess and ambient_sess[0] == "bad_ambient"
            )
            cur_cdx_ep_sess: Any = (
                ("bad_ep", anon_idx)
                if not eff_cdx_ok
                else (cdx_s_val if cdx_s_val is not None else ambient_sess)
            )
            is_failed_codex_billing = (
                is_failure_event_kind(kind) or failed or cdx_item_err
            ) and event_carries_billing_fields(event)
            open_tids_cdx = cdx_open_tids_by_sess.setdefault(cur_cdx_ep_sess, {})
            if kind != "turn.completed" and not is_failed_codex_billing:
                if kind not in ("thread.started", "session.started", "session.created", "system"):
                    cdx_last_anon_bound_tid[cur_cdx_ep_sess] = None
                    if cdx_anon_done.get(cur_cdx_ep_sess, False):
                        cdx_anon_epoch[cur_cdx_ep_sess] = cdx_anon_epoch.get(cur_cdx_ep_sess, 0) + 1
                        cdx_anon_done[cur_cdx_ep_sess] = False
                    f_ct, ok_ct, tid_ct = find_codex_turn_id_on_event(
                        event, allow_request_id_fallback=(kind == "turn.started")
                    )
                    if f_ct:
                        if ok_ct:
                            if len(open_tids_cdx) == 1 and _CDX_SENTINEL_UNTAGGED_TS in open_tids_cdx:
                                open_tids_cdx.clear()
                            if (
                                tid_ct not in cdx_completed_tids_by_sess.get(cur_cdx_ep_sess, set())
                                and tid_ct not in open_tids_cdx
                            ):
                                open_tids_cdx[tid_ct] = None
                        else:
                            reply.incomplete = True
                            open_tids_cdx.setdefault(_CDX_SENTINEL_BAD_TID, None)
                    elif kind == "turn.started":
                        if not open_tids_cdx:
                            open_tids_cdx[_CDX_SENTINEL_UNTAGGED_TS] = None
                        else:
                            open_tids_cdx.setdefault(_CDX_SENTINEL_COMPETING_UNTAGGED, None)
                continue
            # A single exec is a single user turn. Replayed cumulative events replace prior ones,
            # while multiple anonymous turns separated by turn.started/activity remain disjoint and fail closed.
            cur_cdx_ep = cdx_anon_epoch.get(cur_cdx_ep_sess, 0)
            codex_id_ok, key, anon_idx = resolve_codex_turn_key(
                event,
                anon_idx,
                ambient_session=ambient_sess,
                default_epoch=cur_cdx_ep,
            )
            mixed_cdx_turn_id = False
            is_anon_cdx_turn = isinstance(key, tuple) and len(key) >= 1 and key[0] == "codex_default"
            if isinstance(key, tuple) and len(key) == 3 and key[0] == "codex_id":
                tid_fin = str(key[2])
                _rids_ok, _rids_fin, _is_mixed_tid = cdx_req_tracker.observe_terminal(
                    cur_cdx_ep_sess, tid_fin, event
                )
                if _is_mixed_tid:
                    mixed_cdx_turn_id = True
                cdx_last_anon_bound_tid[cur_cdx_ep_sess] = None
                if cdx_anon_done.get(cur_cdx_ep_sess, False):
                    cdx_anon_epoch[cur_cdx_ep_sess] = cdx_anon_epoch.get(cur_cdx_ep_sess, 0) + 1
                    cdx_anon_done[cur_cdx_ep_sess] = False
                if len(open_tids_cdx) == 1 and _CDX_SENTINEL_UNTAGGED_TS in open_tids_cdx:
                    open_tids_cdx.clear()
                open_tids_cdx.pop(tid_fin, None)
                cdx_completed_tids_by_sess.setdefault(cur_cdx_ep_sess, set()).add(tid_fin)
                cdx_explicit_done_tids.add((cur_cdx_ep_sess, tid_fin))
                cdx_seen_explicit_sess.add(cur_cdx_ep_sess)
                if (cur_cdx_ep_sess, tid_fin) in cdx_anon_bound_tids:
                    mixed_cdx_turn_id = True
            elif is_anon_cdx_turn:
                last_bound = cdx_last_anon_bound_tid.get(cur_cdx_ep_sess)
                if last_bound is not None:
                    key = ("codex_id", key[1], last_bound)
                    is_anon_cdx_turn = False
                    if (cur_cdx_ep_sess, last_bound) in cdx_explicit_done_tids:
                        mixed_cdx_turn_id = True
                elif len(open_tids_cdx) == 1 and isinstance(next(iter(open_tids_cdx)), str):
                    bound_tid = next(iter(open_tids_cdx))
                    del open_tids_cdx[bound_tid]
                    key = ("codex_id", key[1], bound_tid)
                    is_anon_cdx_turn = False
                    cdx_completed_tids_by_sess.setdefault(cur_cdx_ep_sess, set()).add(bound_tid)
                    cdx_anon_bound_tids.add((cur_cdx_ep_sess, bound_tid))
                    cdx_last_anon_bound_tid[cur_cdx_ep_sess] = bound_tid
                    cdx_seen_explicit_sess.add(cur_cdx_ep_sess)
                    if (cur_cdx_ep_sess, bound_tid) in cdx_explicit_done_tids:
                        mixed_cdx_turn_id = True
                else:
                    if open_tids_cdx and not (len(open_tids_cdx) == 1 and _CDX_SENTINEL_UNTAGGED_TS in open_tids_cdx):
                        mixed_cdx_turn_id = True
                    if len(open_tids_cdx) == 1 and _CDX_SENTINEL_UNTAGGED_TS in open_tids_cdx:
                        open_tids_cdx.clear()
                    cdx_anon_done[cur_cdx_ep_sess] = True
                    cdx_seen_unbound_anon_sess.add(cur_cdx_ep_sess)
            else:
                cdx_last_anon_bound_tid[cur_cdx_ep_sess] = None
                if cdx_anon_done.get(cur_cdx_ep_sess, False):
                    cdx_anon_epoch[cur_cdx_ep_sess] = cdx_anon_epoch.get(cur_cdx_ep_sess, 0) + 1
                    cdx_anon_done[cur_cdx_ep_sess] = False
                mixed_cdx_turn_id = True
            raw_explicit_billing_scopes.add(("bad", key) if not cdx_s_ok else cdx_s_val)
            sess_tag_cdx: Any = (
                ("bad", key)
                if not eff_cdx_ok
                else (cdx_s_val if cdx_s_val is not None else ambient_sess)
            )
            billing_session_scopes.add(sess_tag_cdx)
            event = {**event, "_session_scope": sess_tag_cdx}
            if (
                not codex_id_ok
                or not eff_cdx_ok
                or is_failed_codex_billing
                or mixed_cdx_turn_id
                or (is_anon_cdx_turn and cur_cdx_ep > 0)
            ):
                reply.incomplete = True
                event = {**event, "_incomplete_step": True}
        elif protocol == "opencode":
            raw_event = event
            item = raw_event.get("part")
            part_is_dict = isinstance(item, dict)
            oc_part_err, oc_part_bad = (
                inspect_error_and_status_flags(
                    item, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                )
                if part_is_dict
                else (False, False)
            )
            is_failed_oc_billing = (
                is_failure_event_kind(kind) or failed or oc_part_err
            ) and event_carries_billing_fields(raw_event)
            if not part_is_dict:
                if kind != "step_finish" and not is_failed_oc_billing:
                    continue
                reply.incomplete = True
                item = {}
            else:
                if isinstance(item.get("_json_dup_keys"), dict) and any(
                    k in item["_json_dup_keys"] for k in ("type", "status", "error", "is_error", "text")
                ):
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                if oc_part_bad:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                if oc_part_err:
                    reply.incomplete = True
                    _assign_reply_failure(reply, raw_event, item, include_result_fields=True)
                reply.session = str(raw_event.get("sessionID") or reply.session)
                if item.get("modelID"):
                    reply.models.add(str(item["modelID"]))
                item_dup_keys = item.get("_json_dup_keys")
                if isinstance(item_dup_keys, dict) and "modelID" in item_dup_keys:
                    reply.models.update(str(m) for m in item_dup_keys["modelID"] if m)
                if kind == "text":
                    raw_oc_txt = item.get("text", "")
                    if type(raw_oc_txt) is not str:
                        saw_conflicting_event_type = True
                        reply.incomplete = True
                    else:
                        messages.append(raw_oc_txt)
                if kind != "step_finish" and not is_failed_oc_billing:
                    continue
                if is_failed_oc_billing:
                    reply.incomplete = True
            norm_usage, alt_oc_usages, cache_ok, oc_usage_conflict = normalize_opencode_usage_candidates(
                item, raw_event
            )
            has_raw_sc, raw_sc_val, raw_sc_conflict = reconcile_opencode_step_cost(item, raw_event)
            has_raw_tc, raw_tc_val, raw_tc_conflict = reconcile_opencode_total_cost(item, raw_event)
            oc_s_ok, oc_s_val = resolve_event_session_scope(
                raw_event, part=(item if part_is_dict else None)
            )
            if "part" in raw_event and not part_is_dict and raw_event.get("part") is not None:
                oc_s_ok = False
            eff_oc_ok = oc_s_ok and not (
                oc_s_val is None and isinstance(ambient_sess, tuple) and ambient_sess and ambient_sess[0] == "bad_ambient"
            )
            eff_oc_sess: Any = oc_s_val if oc_s_val is not None else ambient_sess
            id_valid, id_str = resolve_opencode_step_id(item, raw_event, part_is_dict=part_is_dict)
            is_anon_step = (not id_valid) or (not eff_oc_ok)
            if is_anon_step:
                reply.incomplete = True
                key: Any = ("anon", anon_idx)
                anon_idx += 1
            else:
                key = ("id", eff_oc_sess, id_str)
            raw_explicit_billing_scopes.add(("bad", key) if not oc_s_ok else oc_s_val)
            sess_tag_oc: Any = ("bad", key) if not eff_oc_ok else eff_oc_sess
            billing_session_scopes.add(sess_tag_oc)
            if norm_usage is None:
                reply.incomplete = True
                event = {"_incomplete_step": True, "_session_scope": sess_tag_oc}
                if (
                    oc_usage_conflict
                    or bool(raw_event.get("_json_dup_conflict"))
                    or (part_is_dict and bool(item.get("_json_dup_conflict")))
                ):
                    event["_json_dup_conflict"] = True
                if has_raw_sc:
                    event["step_cost_usd"] = raw_sc_val
                if has_raw_tc:
                    event["total_cost_usd"] = raw_tc_val
                if raw_sc_conflict or raw_tc_conflict:
                    event["_step_cost_conflict"] = True
                if collect_raw_model_usage_maps(raw_event)[0]:
                    event["_opencode_mu_raw"] = raw_event
            else:
                if not cache_ok:
                    reply.incomplete = True
                has_oc_dup = (
                    oc_usage_conflict
                    or any(
                        bool(d.get("_json_dup_conflict"))
                        for d in (raw_event, item)
                        if isinstance(d, dict)
                    )
                    or bool(norm_usage.get("_json_dup_conflict"))
                )
                if has_oc_dup:
                    reply.incomplete = True
                    norm_usage = {**norm_usage, "_json_dup_conflict": True}
                event = {"usage": norm_usage, "_session_scope": sess_tag_oc}
                if alt_oc_usages:
                    event["_json_dup_keys"] = {"usage": alt_oc_usages}
                if is_anon_step or not cache_ok or has_oc_dup or is_failed_oc_billing:
                    event["_incomplete_step"] = True
                if has_oc_dup:
                    event["_json_dup_conflict"] = True
                if has_raw_sc:
                    event["step_cost_usd"] = raw_sc_val
                if has_raw_tc:
                    event["total_cost_usd"] = raw_tc_val
                if raw_sc_conflict or raw_tc_conflict:
                    event["_step_cost_conflict"] = True
                if collect_raw_model_usage_maps(raw_event)[0]:
                    event["_opencode_mu_raw"] = raw_event
        else:
            nested_other_err = False
            failed_nested_recs: list[dict[str, Any]] = []
            if event.get("role") == "assistant" or kind == "assistant":
                msg = event.get("message", event)
                if isinstance(msg, dict):
                    msg_dups = msg.get("_json_dup_keys")
                    if isinstance(msg_dups, dict) and any(
                        k in msg_dups for k in ("type", "event", "role", "content", "is_error", "status", "error")
                    ):
                        saw_conflicting_event_type = True
                        reply.incomplete = True
                    if msg is not event:
                        m_err, m_bad = inspect_error_and_status_flags(
                            msg, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                        )
                        if m_bad:
                            saw_conflicting_event_type = True
                            reply.incomplete = True
                        if m_err:
                            nested_other_err = True
                            reply.incomplete = True
                            if len(failed_nested_recs) < 16:
                                failed_nested_recs.append(msg)
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    valid_txt_chunks: list[str] = []
                    for x in content:
                        if isinstance(x, dict):
                            x_dups = x.get("_json_dup_keys")
                            if isinstance(x_dups, dict) and any(
                                k in x_dups for k in ("type", "event", "text", "content", "is_error", "status", "error")
                            ):
                                saw_conflicting_event_type = True
                                reply.incomplete = True
                            x_err, x_bad = inspect_error_and_status_flags(
                                x, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                            )
                            if x_bad:
                                saw_conflicting_event_type = True
                                reply.incomplete = True
                            if x_err:
                                nested_other_err = True
                                reply.incomplete = True
                                if len(failed_nested_recs) < 16:
                                    failed_nested_recs.append(x)
                            if "text" in x:
                                if type(x.get("text")) is not str:
                                    saw_conflicting_event_type = True
                                    reply.incomplete = True
                                else:
                                    valid_txt_chunks.append(x["text"])
                            elif x.get("type") == "text":
                                saw_conflicting_event_type = True
                                reply.incomplete = True
                    content = "".join(valid_txt_chunks)
                elif content is not None and type(content) is not str:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
                if type(content) is str:
                    reply.output = content
            for rk_oth in ("result", "response", "output"):
                if rk_oth not in event:
                    continue
                rv_oth = event.get(rk_oth)
                if isinstance(rv_oth, dict):
                    r_dups = rv_oth.get("_json_dup_keys")
                    if isinstance(r_dups, dict) and any(
                        k in r_dups for k in ("type", "event", "status", "is_error", "error", "response", "result", "output")
                    ):
                        saw_conflicting_event_type = True
                        reply.incomplete = True
                    r_err, r_bad = inspect_error_and_status_flags(
                        rv_oth, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                    )
                    if r_bad:
                        saw_conflicting_event_type = True
                        reply.incomplete = True
                    if r_err:
                        nested_other_err = True
                        reply.incomplete = True
                        if len(failed_nested_recs) < 16:
                            failed_nested_recs.append(rv_oth)
                elif rk_oth == "output" and isinstance(rv_oth, list):
                    for out_el in rv_oth:
                        if isinstance(out_el, dict):
                            el_dups = out_el.get("_json_dup_keys")
                            if isinstance(el_dups, dict) and any(
                                k in el_dups for k in ("type", "event", "status", "is_error", "error", "text", "content")
                            ):
                                saw_conflicting_event_type = True
                                reply.incomplete = True
                            el_err, el_bad = inspect_error_and_status_flags(
                                out_el, check_nested_type=True, allow_recoverable_tool_items=allow_recov_tools
                            )
                            if el_bad:
                                saw_conflicting_event_type = True
                                reply.incomplete = True
                            if el_err:
                                nested_other_err = True
                                reply.incomplete = True
                                if len(failed_nested_recs) < 16:
                                    failed_nested_recs.append(out_el)
                        elif type(out_el) is not str:
                            saw_conflicting_event_type = True
                            reply.incomplete = True
                elif rv_oth is not None and type(rv_oth) is not str:
                    saw_conflicting_event_type = True
                    reply.incomplete = True
            if nested_other_err and not failed:
                _assign_reply_failure(reply, event, include_result_fields=True)
            raw_other_result = event.get("result", event.get("response", event.get("output")))
            is_failed_other_billing = (
                is_failure_event_kind(kind) or failed or nested_other_err
            ) and event_carries_billing_fields(event)
            if kind not in ("result", "complete", "done", None) and not is_failed_other_billing:
                continue
            if kind is None and any(x in event for x in ("role", "tool_call_id")) and not is_failed_other_billing:
                continue
            result = raw_other_result
            if type(result) is str:
                reply.output = result
            elif result is not None and not isinstance(result, dict) and not (
                "result" not in event and "response" not in event and isinstance(result, list)
            ):
                saw_conflicting_event_type = True
                reply.incomplete = True
            if (
                event.get("status") in ("failed", "cancelled", "error")
                or event.get("error")
                or _record_has_http_failure_status(event, allow_recoverable_tool_items=allow_recov_tools)
            ):
                _assign_reply_failure(reply, event, include_result_fields=True)
            oth_s_ok, oth_s_val = resolve_event_session_scope(event)
            eff_oth_ok = oth_s_ok and not (
                oth_s_val is None and isinstance(ambient_sess, tuple) and ambient_sess and ambient_sess[0] == "bad_ambient"
            )
            eff_oth_sess: Any = oth_s_val if oth_s_val is not None else ambient_sess
            if not eff_oth_ok:
                reply.incomplete = True
                key = ("total_anon", anon_idx)
                anon_idx += 1
                sess_tag_oth: Any = ("bad", key)
                event = {**event, "_incomplete_step": True, "_session_scope": sess_tag_oth}
            else:
                key = ("total", eff_oth_sess)
                sess_tag_oth = eff_oth_sess
                event = {**event, "_session_scope": sess_tag_oth}
            raw_explicit_billing_scopes.add(("bad", key) if not oth_s_ok else oth_s_val)
            billing_session_scopes.add(sess_tag_oth)
            if is_failed_other_billing:
                reply.incomplete = True
                event = {**event, "_incomplete_step": True}
        parts[key] = event
    mixed_cdx_sessions = cdx_seen_unbound_anon_sess & cdx_seen_explicit_sess
    if (
        len(explicit_stream_sessions) > 1
        or len(billing_session_scopes) > 1
        or len(raw_explicit_billing_scopes) > 1
        or bool(mixed_cdx_sessions)
    ):
        reply.incomplete = True
        parts = {k: {**v, "_incomplete_step": True} for k, v in parts.items()}
    reply.billing = list(parts.values())
    if messages:
        reply.output = "".join(messages)
    if (
        not records
        and text
        and protocol
        not in ("codex", "opencode", "claude", "qwen", "kimi", "qoder", "agy", "mcode")
    ):
        reply.output = text
    if saw_conflicting_event_type and (
        not reply.failure
        or (
            reply.failure not in _CANONICAL_PROVIDER_FAILURE_CODES
            and not classify_provider_failure_text(reply.failure)
        )
    ):
        reply.failure = "invalid_response_schema: conflicting cli event type"
    return reply


class LostLease(Exception):
    def __init__(
        self,
        *,
        started: bool = True,
        stdout: str | bytes | None = None,
        stderr: str | bytes | None = None,
    ) -> None:
        super().__init__()
        self.started = started
        self.stdout = stdout
        self.stderr = stderr


def _stream_to_text(buf: str | bytes | None) -> str:
    if isinstance(buf, str):
        raw_s = buf
    elif isinstance(buf, (bytes, bytearray)):
        raw_s = bytes(buf).decode("utf-8", errors="replace")
    else:
        return ""
    return raw_s.replace("\r\n", "\n").replace("\r", "\n")


def _merge_stream_text(prev: str, cur: str) -> str:
    if not cur:
        return prev
    if not prev or cur.startswith(prev):
        return cur
    prev_trimmed = prev.rstrip("\ufffd")
    if prev_trimmed and (len(prev) - len(prev_trimmed) <= 3) and cur.startswith(prev_trimmed):
        return cur
    if prev.startswith(cur):
        return prev
    return prev + cur


def monitored_run(
    cmd: list[str],
    *,
    timeout: float,
    input: str | None,
    progress: Callable[[], bool] | None,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """A disappearing owner must not leave an editable CLI or descendant running."""
    deadline = time.monotonic() + timeout
    if progress:
        try:
            valid = progress()
        except Exception as exc:
            raise LostLease(started=False) from exc
        if not valid:
            raise LostLease(started=False)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
        errors="replace",
        **kwargs,
    )
    acc_stdout = ""
    acc_stderr = ""

    def _terminate_and_drain() -> tuple[str, str]:
        nonlocal acc_stdout, acc_stderr
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            rem_out, rem_err = proc.communicate(timeout=0.5)
            acc_stdout = _merge_stream_text(acc_stdout, _stream_to_text(rem_out))
            acc_stderr = _merge_stream_text(acc_stderr, _stream_to_text(rem_err))
        except subprocess.TimeoutExpired as te_drain:
            raw_drain_out = te_drain.stdout if te_drain.stdout is not None else getattr(te_drain, "output", None)
            acc_stdout = _merge_stream_text(acc_stdout, _stream_to_text(raw_drain_out))
            acc_stderr = _merge_stream_text(acc_stderr, _stream_to_text(te_drain.stderr))
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
        return acc_stdout, acc_stderr

    completed_normally = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out_s, err_s = _terminate_and_drain()
                raise subprocess.TimeoutExpired(cmd, timeout, output=out_s, stderr=err_s)
            try:
                stdout, stderr = proc.communicate(
                    input=input, timeout=min(remaining, 0.2) if progress else remaining
                )
                completed_normally = True
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired as te:
                input = None
                raw_te_out = te.stdout if te.stdout is not None else getattr(te, "output", None)
                acc_stdout = _merge_stream_text(acc_stdout, _stream_to_text(raw_te_out))
                acc_stderr = _merge_stream_text(acc_stderr, _stream_to_text(te.stderr))
                if time.monotonic() >= deadline:
                    out_s, err_s = _terminate_and_drain()
                    raise subprocess.TimeoutExpired(cmd, timeout, output=out_s, stderr=err_s) from te
                if progress:
                    try:
                        valid = progress()
                    except Exception as exc:
                        out_s, err_s = _terminate_and_drain()
                        raise LostLease(started=True, stdout=out_s, stderr=err_s) from exc
                    if not valid:
                        out_s, err_s = _terminate_and_drain()
                        raise LostLease(started=True, stdout=out_s, stderr=err_s)
    finally:
        # Always terminate the entire child process group (start_new_session=True)
        # even after normal exit so background localhost servers spawned during an
        # attempt cannot survive into independent Oracle verification.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        if proc.poll() is None:
            proc.wait()
