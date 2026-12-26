"""Thin ToolFreeInference client for single-turn OpenAI-compatible HTTP endpoints.

Kapi v2.0.0 permanently retired the built-in HTTP coding tool-calling loop:
coding work MUST run through first-class NativeWorker CLI/ACP clients
(agy, codex, claude, orca, t3, mcode, etc.). OpenAI-compatible HTTP endpoints
execute single-turn Chat Completions only (zero tools, zero file writes, zero
shell execution).
"""

from __future__ import annotations

import http.client
import json
import math
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _parse_usage(
    profile: Any,
    usage: Any,
    *,
    estimate_cost_usd: Callable[..., float],
) -> tuple[int, int, int, float | None, float]:
    """Return (input_tokens, output_tokens, cached_input_tokens, exact_usd_or_None, floor_usd)."""
    if not isinstance(usage, dict):
        return 0, 0, 0, None, 0.0

    prompt_tok = _safe_int(usage.get("prompt_tokens"))
    if prompt_tok is None:
        prompt_tok = _safe_int(usage.get("input_tokens"))
    comp_tok = _safe_int(usage.get("completion_tokens"))
    if comp_tok is None:
        comp_tok = _safe_int(usage.get("output_tokens"))
    total_tok = _safe_int(usage.get("total_tokens"))

    cached_tok = 0
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    if isinstance(details, dict):
        c = _safe_int(details.get("cached_tokens"))
        if c is not None:
            cached_tok = c
    else:
        c = _safe_int(usage.get("cache_read_input_tokens"))
        if c is None:
            c = _safe_int(usage.get("prompt_cache_hit_tokens"))
        if c is None:
            c = _safe_int(usage.get("cached_tokens"))
        if c is not None:
            cached_tok = c

    max_rate = max(
        float(getattr(profile, "input_usd_per_1m", 0.0) or 0.0),
        float(getattr(profile, "output_usd_per_1m", 0.0) or 0.0),
        float(getattr(profile, "cached_input_usd_per_1m", 0.0) or 0.0),
    )

    if prompt_tok is not None and comp_tok is not None:
        if cached_tok > prompt_tok:
            floor_usd = round(((max(prompt_tok, cached_tok) + comp_tok) / 1_000_000.0) * max_rate, 6)
            return prompt_tok, comp_tok, cached_tok, None, floor_usd
        cached_clamped = min(cached_tok, prompt_tok)
        base_usd = estimate_cost_usd(
            profile, prompt_tok, comp_tok, cached_input_tokens=cached_clamped
        )
        extra_usd = 0.0
        if total_tok is not None and total_tok > prompt_tok + comp_tok:
            extra_tok = total_tok - (prompt_tok + comp_tok)
            extra_usd = (extra_tok / 1_000_000.0) * max_rate
        total_usd = round(base_usd + extra_usd, 6)
        return prompt_tok, comp_tok, cached_clamped, total_usd, total_usd

    if total_tok is not None:
        floor_usd = round((total_tok / 1_000_000.0) * max_rate, 6)
        return prompt_tok or 0, comp_tok or 0, 0, None, floor_usd

    return prompt_tok or 0, comp_tok or 0, 0, None, 0.0


def dispatch_tool_free_openai_compat(
    profile: Any,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    http_opener: Callable[..., Any],
    system_prompt: str = "",
    max_input_tokens: int = 80_000,
    max_budget_usd: float | None = None,
    enforce_budget_cap: bool = True,
    progress_callback: Callable[[], bool] | None = None,
) -> Any:
    """Execute a single-turn tool-free Chat Completions request (never sends tools)."""
    from . import router as _r

    if not _r._is_valid_http_url(profile.base_url or ""):
        return _r.ExecutionResult(
            ok=False,
            output="",
            exit_code=4,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"profile {profile.name!r} has invalid base_url: {profile.base_url!r}",
            dispatched=False,
        )

    api_key = os.environ.get(profile.api_key_env, "") if profile.api_key_env else "local"
    if profile.api_key_env and not api_key:
        return _r.ExecutionResult(
            ok=False,
            output="",
            exit_code=4,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"missing required API key env var: {profile.api_key_env}",
            dispatched=False,
        )

    prompt_bytes = len(system_prompt.encode("utf-8", errors="replace")) + len(
        prompt.encode("utf-8", errors="replace")
    )
    if prompt_bytes > max_input_tokens:
        return _r.ExecutionResult(
            ok=False,
            output="",
            exit_code=2,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=(
                f"prompt exceeds conservative max_input_tokens bound "
                f"({prompt_bytes} bytes > {max_input_tokens})"
            ),
            dispatched=False,
        )

    if not enforce_budget_cap:
        budget_cap = -1.0
    elif max_budget_usd is not None:
        try:
            raw_cap = float(max_budget_usd)
        except (TypeError, ValueError):
            raw_cap = float("nan")
        if not math.isfinite(raw_cap) or raw_cap < 0:
            return _r.ExecutionResult(
                ok=False,
                output="",
                exit_code=4,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.0,
                error=f"invalid max_budget_usd: {max_budget_usd!r}",
                dispatched=False,
            )
        budget_cap = raw_cap
    else:
        budget_cap = _r.estimate_max_reservation_usd(
            profile, max_input_tokens=max_input_tokens, max_output_tokens=16_000
        )

    max_out_tokens = 16_000
    if _r.profile_is_paid(profile) and budget_cap >= 0:
        max_in_rate = _r._max_input_usd_per_1m(profile)
        min_in_cost = (max(1, prompt_bytes) / 1_000_000.0) * max_in_rate
        if min_in_cost > budget_cap + 1e-9:
            return _r.ExecutionResult(
                ok=False,
                output="",
                exit_code=4,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.0,
                error=f"budget cap too small for prompt ({min_in_cost:.6f} > {budget_cap:.6f} USD)",
                dispatched=False,
            )
        rem_usd = max(0.0, budget_cap - min_in_cost)
        out_rate = float(profile.output_usd_per_1m or 0.0)
        if out_rate > 0:
            affordable_out = int((rem_usd / out_rate) * 1_000_000)
            if affordable_out < 1:
                return _r.ExecutionResult(
                    ok=False,
                    output="",
                    exit_code=4,
                    provider=profile.name,
                    model=profile.model,
                    actual_usd=0.0,
                    error="budget cap leaves zero affordable output tokens",
                    dispatched=False,
                )
            max_out_tokens = min(max_out_tokens, affordable_out)

    if progress_callback is not None and not progress_callback():
        return _r.ExecutionResult(
            ok=False,
            output="",
            exit_code=125,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error="progress_lease_lost",
            dispatched=False,
        )

    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": messages,
        profile.max_tokens_param: max_out_tokens,
    }
    if profile.temperature is not None:
        payload["temperature"] = profile.temperature

    url = profile.base_url.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    raw_bytes = b""
    truncated_200 = False
    try:
        with http_opener(req, timeout=timeout_sec) as resp:
            if hasattr(resp, "read1"):
                chunks: list[bytes] = []
                try:
                    while True:
                        chunk = resp.read1(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                except http.client.IncompleteRead as ir:
                    if ir.partial:
                        chunks.append(ir.partial)
                    truncated_200 = True
                raw_bytes = b"".join(chunks)
            else:
                try:
                    raw_bytes = resp.read()
                except http.client.IncompleteRead as ir:
                    raw_bytes = ir.partial or b""
                    truncated_200 = True
    except urllib.error.HTTPError as exc:
        err_bytes = b""
        err_read_complete = True
        try:
            err_bytes = exc.read()
        except http.client.IncompleteRead as ir:
            err_bytes = ir.partial or b""
            err_read_complete = False
        except Exception:
            err_read_complete = False
        err_in = err_out = err_cached = 0
        err_cost: float | None = None
        err_floor = 0.0
        err_body_ok = False
        err_has_choices = False
        err_has_any_usage = False
        try:
            err_body = json.loads(err_bytes.decode("utf-8", errors="replace"))
            if isinstance(err_body, dict):
                err_body_ok = True
                err_has_choices = bool(
                    err_body.get("choices")
                    or err_body.get("output_text")
                    or err_body.get("output")
                    or err_body.get("content")
                    or err_body.get("text")
                )
                raw_usage = err_body.get("usage")
                if raw_usage is not None and raw_usage != {}:
                    err_has_any_usage = True
                if isinstance(raw_usage, dict):
                    err_in, err_out, err_cached, exact_u, err_floor = _parse_usage(
                        profile, raw_usage, estimate_cost_usd=_r.estimate_cost_usd
                    )
                    err_cost = exact_u if exact_u is not None else (err_floor if err_floor > 0 else None)
                    if err_has_any_usage and (err_cost is None or err_cost <= 0.0):
                        err_cost = None
        except Exception:
            pass
        err_text = err_bytes.decode("utf-8", errors="replace")
        auth_code = ""
        if exc.code == 401:
            auth_code = "auth_required"
        elif exc.code == 403:
            auth_code = "permission_denied"
        elif exc.code in (402, 429):
            auth_code = "quota_or_rate_limit"
        pre_inf_auth = bool(
            auth_code
            and err_read_complete
            and (err_body_ok or not err_bytes.strip())
            and not err_has_choices
            and not err_has_any_usage
            and err_in == 0
            and err_out == 0
            and err_cached == 0
            and (err_cost is None or err_cost == 0.0)
            and err_floor == 0.0
        )
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source="zero_token_auth_error" if pre_inf_auth else ("chat_usage" if err_cost is not None else "unknown"),
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=err_in,
            output_tokens=err_out,
            cached_input_tokens=err_cached,
            actual_usd=0.0 if pre_inf_auth else err_cost,
            known_usd=0.0 if pre_inf_auth else (err_floor if err_floor > 0 else None),
            provider_failure_code=auth_code,
            pre_inference_auth_failure=pre_inf_auth,
            error=f"http dispatch failed: HTTP {exc.code}: {exc.reason}" + (f" ({err_text[:120]})" if err_text else ""),
        )
    except TimeoutError:
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source="unknown",
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            actual_usd=None,
            error=f"dispatch timeout exceeded ({timeout_sec}s)",
        )
    except Exception as exc:
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source="unknown",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=None,
            error=f"http_request_error: {exc}",
        )

    try:
        body = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source="unknown",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=None,
            error=f"invalid_json_response: {exc}",
        )
    if not isinstance(body, dict):
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source="unknown",
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            actual_usd=None,
            error="invalid_response_schema: root must be object",
        )

    in_tok, out_tok, cached_tok, exact_usd, floor_usd = _parse_usage(
        profile, body.get("usage"), estimate_cost_usd=_r.estimate_cost_usd
    )
    usage_source = "chat_usage" if exact_usd is not None else "unknown"
    effective_usd = exact_usd if exact_usd is not None else (floor_usd if floor_usd > 0 else None)

    reported_model = body.get("model")
    if isinstance(reported_model, str) and reported_model.strip():
        if not _r._model_matches(profile, reported_model.strip()):
            return _r.ExecutionResult(
                ok=False,
                output="",
                usage_source=usage_source,
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                identity_drift=True,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_input_tokens=cached_tok,
                actual_usd=effective_usd,
                known_usd=floor_usd if floor_usd > 0 else effective_usd,
                error="model_identity_drift",
            )

    if truncated_200:
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source=usage_source,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            actual_usd=effective_usd,
            known_usd=floor_usd if floor_usd > 0 else effective_usd,
            error="http_incomplete_read",
        )

    if _r.profile_is_paid(profile) and budget_cap >= 0:
        check_usd = exact_usd if exact_usd is not None else floor_usd
        if check_usd > budget_cap + 1e-9:
            return _r.ExecutionResult(
                ok=False,
                output="",
                usage_source=usage_source,
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_input_tokens=cached_tok,
                actual_usd=check_usd,
                known_usd=floor_usd if floor_usd > 0 else check_usd,
                error=f"budget cap exceeded ({check_usd:.6f} > {budget_cap:.6f} USD)",
            )

    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source=usage_source,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            actual_usd=effective_usd,
            known_usd=floor_usd if floor_usd > 0 else effective_usd,
            error="invalid_response_schema: missing choices[0]",
        )
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source=usage_source,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            actual_usd=effective_usd,
            known_usd=floor_usd if floor_usd > 0 else effective_usd,
            error="invalid_response_schema: missing message",
        )
    if msg.get("tool_calls"):
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source=usage_source,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            actual_usd=effective_usd,
            known_usd=floor_usd if floor_usd > 0 else effective_usd,
            error=(
                "http_coding_loop_removed: openai_compat is ToolFreeInference only; "
                "use a NativeWorker CLI/ACP provider (agy/codex/claude/orca/t3/mcode) for coding"
            ),
        )
    if not isinstance(msg.get("content"), str):
        return _r.ExecutionResult(
            ok=False,
            output="",
            usage_source=usage_source,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            actual_usd=effective_usd,
            known_usd=floor_usd if floor_usd > 0 else effective_usd,
            error="invalid_response_schema: missing message.content",
        )

    return _r.ExecutionResult(
        ok=True,
        output=msg["content"],
        usage_source=usage_source,
        exit_code=0,
        provider=profile.name,
        model=profile.model,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached_tok,
        actual_usd=exact_usd,
        known_usd=exact_usd if exact_usd is not None else floor_usd,
    )
