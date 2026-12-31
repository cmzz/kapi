"""Vendor-agnostic multi-engine & Chinese/open-source model router for Kapi 3.2.

Decouples Kapi from any single subscription (Claude Code / Codex / Cursor) by
supporting:
1. Direct OpenAI-compatible HTTP models (DeepSeek, Qwen, MiMo, GLM, Kimi,
   MiniMax, local Ollama/vLLM, or custom endpoints).
2. External coding CLIs (claude, codex, opencode, dsh/DeepSeek Harness, aider,
   or custom shell commands).

Enforces Constitution v3 Invariant 1 (cross-vendor Generator != Verifier) and
Invariant 4 (cost-tiered routing with hard USD estimation).
"""

from __future__ import annotations

from .. import _legacy

import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from . import cli_events, tool_free as _tool_free

# Kapi-internal variables (and their legacy spelling) are never forwarded to model CLIs.
_INTERNAL_ENV_PREFIXES = (_legacy.ENV_PREFIX, _legacy.LEGACY_INTERNAL_ENV_PREFIX)


class RouterError(Exception):
    """Base error for routing / adapter execution."""


class CrossVendorViolationError(RouterError):
    """Raised when generator and verifier resolve to the same vendor."""


@dataclass(frozen=True)
class ModelProfile:
    """Configuration for a single execution or verification backend."""

    name: str
    vendor: str
    adapter: str  # 'openai_compat' | 'cli' | 'handoff'
    tier: str  # 'cheap' | 'mid' | 'premium' | 'local'
    model: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    base_url: str = ""
    api_key_env: str = ""
    cli_bin: str = ""
    cli_args: tuple[str, ...] = field(default_factory=tuple)
    cached_input_usd_per_1m: float | None = None
    passthrough_env: tuple[str, ...] = field(default_factory=tuple)

    protocol: str = ""  # CLI event dialect; resolved from binary if omitted
    transport: str = ""  # stdin or argv
    provider: str = ""  # T3 provider id
    tool_mode: str = "tools"  # tools or text
    max_tokens_param: str = "max_tokens"
    temperature: float | None = 0.2
    reservation_usd: float | None = None  # soft, opaque CLI usage only

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "cli_args": list(self.cli_args), "passthrough_env": list(self.passthrough_env)}


_OMITTED_EXEC_USAGE_SOURCE: Any = object()


def is_invalid_or_reserved_exec_usage_source(raw_us: Any) -> bool:
    """Return True when ExecutionResult.usage_source is non-string, whitespace-only, or non-measured fallback."""
    if raw_us is _OMITTED_EXEC_USAGE_SOURCE:
        return False
    if not isinstance(raw_us, str):
        return True
    if raw_us == "":
        return False
    return raw_us.strip().lower() in ("", "reserved", "estimated", "unknown", "unmeasured")


def exec_result_has_invalid_usage_source(res: Any, *, actual_usd: Any = None) -> bool:
    """Return True when an ExecutionResult carries non-measured provenance, including explicit ``usage_source=''`` on positive spend."""
    if res is None:
        return True
    raw_us = getattr(res, "usage_source", "")
    if is_invalid_or_reserved_exec_usage_source(raw_us):
        return True
    if bool(getattr(res, "_usage_source_explicit_empty", False)):
        disp = bool(getattr(res, "dispatched", True))
        act = actual_usd if actual_usd is not None else getattr(res, "actual_usd", None)
        is_zero_cancel = ((not disp) and act is not None and not isinstance(act, bool) and isinstance(act, (int, float)) and math.isfinite(float(act)) and float(act) == 0.0)
        if not is_zero_cancel:
            return True
    return False


def resolve_exec_usage_source_for_store(res: Any, *, actual_usd: Any = None) -> str | None:
    """Normalize an ExecutionResult's usage_source for store persistence without promoting explicit ``""``."""
    if res is None:
        return None
    raw_us = getattr(res, "usage_source", "")
    disp = bool(getattr(res, "dispatched", True))
    act = actual_usd if actual_usd is not None else getattr(res, "actual_usd", None)
    if bool(getattr(res, "uncertain", False)) or exec_result_has_invalid_usage_source(res, actual_usd=act):
        return "reserved"
    if raw_us == "":
        if ((not disp) and act is not None and not isinstance(act, bool) and isinstance(act, (int, float)) and math.isfinite(float(act)) and float(act) == 0.0):
            return ""
        return None
    return str(raw_us)


@dataclass(frozen=True)
class ExecutionResult:
    """Normalized result returned by any CLI or HTTP worker adapter.

    ``actual_usd=None`` signals that a remote/CLI request was dispatched but
    its real cost is unknown (e.g., timeout/network abort), instructing the
    store to conservatively retain the pre-dispatch reservation.
    """

    ok: bool
    output: str
    exit_code: int
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    actual_usd: float | None = None
    error: str = ""
    dispatched: bool = True
    cached_input_tokens: int = 0
    uncertain: bool = False
    usage_source: str = field(default=_OMITTED_EXEC_USAGE_SOURCE)
    session_id: str = ""
    turn_id: str = ""
    identity_drift: bool = False
    known_usd: float | None = None
    provider_failure_code: str = ""
    pre_inference_auth_failure: bool = False
    usage_limit_event: dict[str, Any] | None = None
    actual_retry_strategy: str = ""
    diagnostic_tail: str = ""
    _usage_source_explicit_empty: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        raw_us = self.usage_source
        if raw_us is _OMITTED_EXEC_USAGE_SOURCE:
            object.__setattr__(self, "usage_source", "")
            object.__setattr__(self, "_usage_source_explicit_empty", False)
        else:
            is_exp_empty = isinstance(raw_us, str) and raw_us == ""
            object.__setattr__(self, "_usage_source_explicit_empty", is_exp_empty)
        # Rejection is authoritative even if a transport concurrently reports
        # an auth/permission warning, an overrun, a timeout or a nonzero exit.
        # Preserve the daemon's existing error contract and all accounting data.
        if self.identity_drift or self.error == "model_identity_drift":
            object.__setattr__(self, "identity_drift", True)
            object.__setattr__(self, "error", "model_identity_drift")
            object.__setattr__(self, "ok", False)
        if (
            self.known_usd is None
            and not self.uncertain
            and not exec_result_has_invalid_usage_source(self, actual_usd=self.actual_usd)
            and self.actual_usd is not None
            and isinstance(self.actual_usd, (int, float))
            and not isinstance(self.actual_usd, bool)
            and math.isfinite(float(self.actual_usd))
            and float(self.actual_usd) >= 0.0
        ):
            object.__setattr__(self, "known_usd", float(self.actual_usd))


BUILTIN_PROFILES: dict[str, ModelProfile] = {
    # --- Chinese & Open-Source Direct API (OpenAI-compatible) ---
    "deepseek": ModelProfile(
        name="deepseek",
        vendor="deepseek",
        adapter="openai_compat",
        tier="cheap",
        model="deepseek-chat",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        input_usd_per_1m=0.27,
        output_usd_per_1m=1.10,
    ),
    "deepseek-r1": ModelProfile(
        name="deepseek-r1",
        vendor="deepseek",
        adapter="openai_compat",
        tier="mid",
        model="deepseek-reasoner",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        input_usd_per_1m=0.55,
        output_usd_per_1m=2.19,
    ),
    "qwen": ModelProfile(
        name="qwen",
        vendor="alibaba",
        adapter="openai_compat",
        tier="cheap",
        model="qwen3-coder-plus",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="DASHSCOPE_API_KEY",
        input_usd_per_1m=0.35,
        output_usd_per_1m=1.40,
    ),
    "mimo": ModelProfile(
        name="mimo",
        vendor="xiaomi",
        adapter="openai_compat",
        tier="cheap",
        model="mimo-v2.5-pro",
        base_url="https://api.xiaomimimo.com/v1",
        api_key_env="MIMO_API_KEY",
        input_usd_per_1m=0.20,
        output_usd_per_1m=0.80,
    ),
    "glm": ModelProfile(
        name="glm",
        vendor="zhipu",
        adapter="openai_compat",
        tier="cheap",
        model="glm-4.7",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="ZHIPU_API_KEY",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
    ),
    "kimi": ModelProfile(
        name="kimi",
        vendor="moonshot",
        adapter="openai_compat",
        tier="cheap",
        model="kimi-k2.5",
        base_url="https://api.moonshot.cn/v1",
        api_key_env="MOONSHOT_API_KEY",
        input_usd_per_1m=0.45,
        output_usd_per_1m=1.80,
    ),
    "minimax": ModelProfile(
        name="minimax",
        vendor="minimax",
        adapter="openai_compat",
        tier="cheap",
        model="MiniMax-M2",
        base_url="https://api.minimax.chat/v1",
        api_key_env="MINIMAX_API_KEY",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
    ),
    "ollama": ModelProfile(
        name="ollama",
        vendor="local-ollama",
        adapter="openai_compat",
        tier="local",
        model="qwen3-coder:32b",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env="",
        input_usd_per_1m=0.0,
        output_usd_per_1m=0.0,
    ),
    # Generic GPT needs a model and prices; API syntax does not imply a rate.
    "gpt": ModelProfile(
        name="gpt", vendor="openai", adapter="openai_compat", tier="premium",
        model="", base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY",
        max_tokens_param="max_completion_tokens", temperature=None,
        input_usd_per_1m=0, output_usd_per_1m=0,
    ),
    # Soft reservations are accounting limits, never vendor tariff claims.
    "agy": ModelProfile(
        name="agy", vendor="google", adapter="cli", tier="premium",
        model="gemini-4-neon-high", cli_bin="agy",
        cli_args=("--mode", "auto", "--sandbox", "--output-format", "json", "--print"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "agy-claude": ModelProfile(
        name="agy-claude", vendor="anthropic", adapter="cli", tier="premium",
        model="claude-opus-5-5-high", cli_bin="agy",
        cli_args=("--mode", "auto", "--sandbox", "--output-format", "json", "--print"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "qoder": ModelProfile(
        name="qoder", vendor="qoder", adapter="cli", tier="mid",
        model="", cli_bin="qoder", cli_args=("--permission-mode", "accept_edits", "--output-format", "json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("QODER_PERSONAL_ACCESS_TOKEN",),
    ),
    "qwen-code": ModelProfile(
        name="qwen-code", vendor="alibaba", adapter="cli", tier="cheap",
        model="qwen3-coder-plus", cli_bin="qwen", cli_args=("--approval-mode", "auto-edit", "--output-format", "json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("DASHSCOPE_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    ),
    "kimi-code": ModelProfile(
        name="kimi-code", vendor="moonshot", adapter="cli", tier="mid",
        model="kimi-code", cli_bin="kimi", cli_args=("--output-format", "stream-json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("KIMI_CODE_API_KEY",),
    ),
    "mcode": ModelProfile(
        name="mcode", vendor="minimax", adapter="cli", tier="mid",
        model="MiniMax-M4", cli_bin="mcode", protocol="mcode",
        cli_args=("exec", "--output-format=stream-json"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("MINIMAX_API_KEY",),
    ),
    "zcode": ModelProfile(name="zcode", vendor="zhipu", adapter="handoff", tier="mid", model="glm-5.4", input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5),
    "t3code": ModelProfile(
        name="t3code", vendor="t3", adapter="cli", tier="premium",
        model="", cli_bin="t3", protocol="t3", transport="stdin", passthrough_env=("T3CODE_HOME",),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "cursor": ModelProfile(
        name="cursor", vendor="cursor", adapter="cli", tier="premium",
        model="claude-sonnet-4-6", cli_bin="cursor-agent", protocol="cursor",
        cli_args=("--print", "--output-format", "stream-json", "--force", "--sandbox", "enabled"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("CURSOR_API_KEY",),
    ),
    # --- Vendor-Agnostic Coding CLIs ---
    "claude": ModelProfile(
        name="claude",
        vendor="anthropic",
        adapter="cli",
        tier="premium",
        model="claude-sonnet-4-6",
        cli_bin="claude",
        cli_args=("-p", "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose"),
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
        cached_input_usd_per_1m=0.30,
        passthrough_env=("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"),
    ),
    "codex": ModelProfile(
        name="codex",
        vendor="openai",
        adapter="cli",
        tier="premium",
        model="gpt-6.3-astra",
        cli_bin="codex",
        cli_args=("exec", "--json", "--sandbox", "workspace-write", "-"),
        input_usd_per_1m=2.5,
        output_usd_per_1m=10.0,
        cached_input_usd_per_1m=0.625,
        passthrough_env=("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"),
    ),
    "opencode": ModelProfile(
        name="opencode",
        vendor="opencode",
        adapter="cli",
        tier="cheap",
        model="opencode-default",
        cli_bin="opencode",
        cli_args=("run", "--format", "json"),
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
        passthrough_env=("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "XDG_CONFIG_HOME", "XDG_DATA_HOME"),
    ),
    "dsh": ModelProfile(
        name="dsh",
        vendor="deepseek",
        adapter="cli",
        tier="cheap",
        model="deepseek-harness",
        cli_bin="dsh",
        cli_args=("--profile", "headless"),
        transport="stdin",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
        passthrough_env=("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
    ),
    "aider": ModelProfile(
        name="aider",
        vendor="aider",
        adapter="cli",
        tier="cheap",
        model="aider-default",
        cli_bin="aider",
        cli_args=("--no-auto-commits", "--message"),
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
        passthrough_env=("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"),
    ),
}


def load_profiles(config_path: Path | None = None) -> dict[str, ModelProfile]:
    """Load built-in profiles merged with optional TOML overrides."""
    profiles = dict(BUILTIN_PROFILES)
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    else:
        candidates.extend([_legacy.project_dir(Path.cwd()) / "v3-router.toml", _legacy.user_config_dir() / "v3-router.toml"])
    for path in candidates:
        if not path.is_file():
            continue
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        for name, raw in (data.get("profiles") or {}).items():
            if not isinstance(raw, dict):
                continue
            previous = profiles.get(name)
            if previous is None:
                previous = ModelProfile(name, name, str(raw.get("adapter", "openai_compat")),
                                        "cheap", "", 0.0, 0.0)
            changes = {k: v for k, v in raw.items() if k in previous.to_dict() and k != "name"}
            for key in ("cli_args", "passthrough_env"):
                if key in changes:
                    if not isinstance(changes[key], list) or not all(isinstance(x, str) for x in changes[key]):
                        raise RouterError(f"{name}.{key} must be an array of strings")
                    changes[key] = tuple(changes[key])
            for key in ("input_usd_per_1m", "output_usd_per_1m", "cached_input_usd_per_1m", "reservation_usd", "temperature"):
                if key in changes:
                    if key == "temperature" and changes[key] == "omit":
                        changes[key] = None
                        continue
                    if type(changes[key]) not in (int, float) or not math.isfinite(changes[key]) or changes[key] < 0:
                        raise RouterError(f"{name}.{key} must be a non-negative finite number")
            for key, value in changes.items():
                if isinstance(getattr(previous, key), str) and not isinstance(value, str):
                    raise RouterError(f"{name}.{key} must be a string")
            profiles[name] = replace(previous, **changes)
        break
    return profiles


def load_goal_profiles(repo_root: str | Path) -> dict[str, ModelProfile]:
    """A daemon may serve many repositories. Never resolve a goal from its launch CWD."""
    project = _legacy.project_dir(repo_root) / "v3-router.toml"
    user = _legacy.user_config_dir() / "v3-router.toml"
    return load_profiles(project if project.is_file() else user)


def resolve_profile(name: str, profiles: dict[str, ModelProfile] | None = None) -> ModelProfile:
    catalog = profiles if profiles is not None else load_profiles()
    name = {"cc": "claude", "claude-code": "claude", "antigravity": "agy", "mimo-code": "mimo",
            "kimicode": "kimi-code", "qwencode": "qwen-code", "t3": "t3code",
            "cursor-agent": "cursor"}.get(name.lower(), name)
    if name not in catalog:
        raise RouterError(f"unknown model/tool profile: {name!r}")
    return catalog[name]


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url or "")
        _ = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and not any((parsed.username, parsed.password, parsed.query, parsed.fragment)))


_AGGREGATOR_VENDORS = {"opencode", "aider", "qoder", "t3", "cursor"}

# Multi-model host CLIs whose binary can authentically invoke genuinely orthogonal
# upstream model families (e.g., `agy --model gemini-4-neon-high` [google] vs
# `agy --model claude-opus-5-5-high` [anthropic]). Same upstream vendor ALWAYS conflicts!
_MULTI_MODEL_HOST_BINS = frozenset({"agy", "cursor", "cursor-agent", "opencode"})

# Single-vendor CLIs whose binary ONLY serves one upstream vendor (cannot be spoofed via --model!).
_SINGLE_VENDOR_CLI_BINS: dict[str, str] = {
    "codex": "openai",
    "claude": "anthropic",
}


def with_model_override(profile: ModelProfile, model: str | None) -> ModelProfile:
    """Return a profile copy with an explicit `--model` override applied cleanly.

    Fail-closed: rejects model overrides that attempt to spoof an incompatible upstream
    vendor on a single-vendor CLI (e.g. `codex --model claude-opus-5-5-high`).
    """
    override = (model or "").strip()
    if not override:
        return profile
    bin_name = Path(profile.cli_bin or "").name.strip().lower()
    expected_vendor = _SINGLE_VENDOR_CLI_BINS.get(bin_name)
    if expected_vendor:
        parts = [p for p in override.lower().replace(":", "/").split("/") if p]
        inferred: str | None = None
        for tok in reversed(parts):
            c = _canonicalize_vendor_token(tok)
            if c:
                inferred = c
                break
        if inferred is not None and inferred != expected_vendor:
            raise RouterError(
                f"model_vendor_mismatch:profile={profile.name}(bin={bin_name},vendor={expected_vendor}),model={override}(inferred={inferred})"
            )
    cleaned_args: list[str] = []
    skip_next = False
    for arg in profile.cli_args:
        if skip_next:
            skip_next = False
            continue
        if arg in ("--model", "-m"):
            skip_next = True
            continue
        if arg.startswith("--model="):
            continue
        cleaned_args.append(arg)
    return replace(profile, model=override, cli_args=tuple(cleaned_args))

_KNOWN_CANONICAL_VENDORS = {"deepseek", "alibaba", "openai", "anthropic", "xiaomi", "zhipu", "moonshot", "minimax", "local-ollama", "google"}

_MODEL_VENDOR_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("deepseek",), "deepseek"),
    (("alibaba", "dashscope", "qwen", "tongyi"), "alibaba"),
    (("openai", "gpt-", "o1", "o3", "o4", "codex"), "openai"),
    (("anthropic", "claude", "sonnet", "opus", "haiku"), "anthropic"),
    (("xiaomi", "mimo"), "xiaomi"),
    (("zhipu", "glm", "bigmodel", "zai", "z.ai"), "zhipu"),
    (("google", "gemini", "agy", "antigravity"), "google"),
    (("moonshot", "kimi"), "moonshot"),
    (("minimax",), "minimax"),
    (("ollama", "local-ollama"), "local-ollama"),
)


def is_aggregator_profile(profile: ModelProfile) -> bool:
    """Return True if profile wraps a multi-provider aggregator CLI (by vendor OR binary name)."""
    raw_vendor = profile.vendor.strip().lower()
    bin_name = Path(profile.cli_bin or "").name.strip().lower()
    return bool({raw_vendor, bin_name, profile.protocol} & _AGGREGATOR_VENDORS)


def _canonicalize_vendor_token(token: str) -> str | None:
    t = (token or "").strip().lower()
    if not t:
        return None
    for prefixes, canonical in _MODEL_VENDOR_PREFIXES:
        if any(t == px or t.startswith(px) for px in prefixes):
            return canonical
    return None


def _model_args(args: tuple[str, ...]) -> list[str]:
    options = args[:args.index("--")] if "--" in args else args
    values = []
    for idx, arg in enumerate(options):
        if arg in ("--model", "-m") and idx + 1 < len(options):
            values.append(options[idx + 1].strip())
        elif arg.startswith("--model="):
            values.append(arg.split("=", 1)[1].strip())
    return values


def infer_underlying_vendor(profile: ModelProfile) -> str | None:
    """Infer the upstream behind the actual model selection, not the product."""
    raw_vendor = profile.vendor.strip().lower()
    bin_name = Path(profile.cli_bin or "").name.strip().lower()
    # Single-vendor CLIs (`codex`, `claude`) are bound to their native upstream vendor
    # unless explicitly redirected via an aggregator; prevent model-name spoofing!
    fixed_vendor = _SINGLE_VENDOR_CLI_BINS.get(bin_name)
    agg = is_aggregator_profile(profile)
    is_multi_host = bin_name in _MULTI_MODEL_HOST_BINS
    candidates = [c.lower() for c in _model_args(profile.cli_args)]
    m_name = profile.model.strip().lower()
    if m_name and m_name not in ("opencode-default", "aider-default", "default", profile.name.strip().lower()):
        candidates.append(m_name)
    for item in candidates:
        parts = [p for p in item.replace(":", "/").split("/") if p]
        for token in reversed(parts):
            canon = _canonicalize_vendor_token(token)
            if canon:
                if fixed_vendor and canon != fixed_vendor:
                    # Refuse spoofing a single-vendor CLI as a different vendor
                    return fixed_vendor
                return canon

    if fixed_vendor:
        return fixed_vendor
    # Multi-model hosts (`agy`, `cursor`, `opencode`) MUST have a pinned recognizable model;
    # `auto`/`default`/unrecognized model strings fail closed as unpinned!
    if (agg or is_multi_host) and (not candidates or candidates[0] in ("auto", "router-auto", "default") or is_multi_host):
        if is_multi_host and not candidates:
            return None
        if candidates and candidates[0] in ("auto", "router-auto", "default"):
            return None
        if is_multi_host:
            return None
        return None
    if not agg:
        return _canonicalize_vendor_token(raw_vendor)
    # Aggregator binary with no --model/model match: only accept raw_vendor if it was explicitly set to a known vendor
    if raw_vendor not in _AGGREGATOR_VENDORS:
        canon_v = _canonicalize_vendor_token(raw_vendor)
        if canon_v in _KNOWN_CANONICAL_VENDORS:
            return canon_v
    return None


def profile_is_paid(profile: ModelProfile) -> bool:
    """Return True if any pricing dimension (uncached input, cached input, or output) is positive."""
    return (
        (profile.reservation_usd or 0) > 0
        or profile.input_usd_per_1m > 0
        or profile.output_usd_per_1m > 0
        or (profile.cached_input_usd_per_1m is not None and profile.cached_input_usd_per_1m > 0)
    )


def _max_input_usd_per_1m(profile: ModelProfile) -> float:
    if profile.cached_input_usd_per_1m is not None and math.isfinite(profile.cached_input_usd_per_1m):
        return max(profile.input_usd_per_1m, profile.cached_input_usd_per_1m)
    return profile.input_usd_per_1m


def _protocol(profile: ModelProfile) -> str:
    return profile.protocol or (Path(profile.cli_bin).name if profile.adapter == "cli" else profile.adapter)


def _model(profile: ModelProfile) -> str:
    args = _model_args(profile.cli_args)
    return args[0] if args else profile.model


def canonical_profile_identity(profile: ModelProfile) -> str:
    """Wire format is also the representation stored on pre-3.2 attempts."""
    vendor = infer_underlying_vendor(profile) or "unpinned-aggregator"
    if profile.adapter == "openai_compat":
        try:
            parsed = urllib.parse.urlsplit(profile.base_url.strip())
            host = (parsed.hostname or "").lower()
            if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
                host = "loopback"
            port = parsed.port
            if (parsed.scheme, port) in (("https", 443), ("http", 80)):
                port = None
            endpoint = ("host:" + host + (f":{port}" if port else "")) if host else ""
        except ValueError:
            endpoint = ""
    else:
        endpoint = Path(profile.cli_bin).name.lower()
    return f"{vendor}|{profile.adapter}|{endpoint}|{_model(profile).lower()}"


def identities_conflict(gen_ident: str, ver_profile: ModelProfile) -> bool:
    if not gen_ident:  # older attempts have no identity column
        return False
    gen = gen_ident.lower().split("|")
    ver = canonical_profile_identity(ver_profile).split("|")
    blocked = _AGGREGATOR_VENDORS | {"unpinned-aggregator"}
    if gen[0] in blocked or ver[0] in blocked:
        return True
    gen_canon = _canonicalize_vendor_token(gen[0]) or gen[0]
    if gen_canon == ver[0]:
        return True
    # Allow two profiles sharing a multi-model host CLI binary (e.g. `agy` running
    # Google Gemini vs `agy` running Anthropic Claude) ONLY when BOTH resolve to
    # distinct known upstream model vendors (checked above).
    if len(gen) >= 3 and bool(gen[2]) and gen[1:3] == ver[1:3]:
        if (
            gen[1] == "cli"
            and gen[2] in _MULTI_MODEL_HOST_BINS
            and gen_canon in _KNOWN_CANONICAL_VENDORS
            and ver[0] in _KNOWN_CANONICAL_VENDORS
        ):
            return False
        return True
    return False


def assert_cross_vendor(generator_name: str, verifier_name: str, profiles: dict[str, ModelProfile] | None = None) -> tuple[ModelProfile, ModelProfile]:
    """Enforce Constitution v3 Invariant 1: Generator upstream != Verifier upstream."""
    gen = resolve_profile(generator_name, profiles)
    ver = resolve_profile(verifier_name, profiles)
    for role, prof in (("Generator", gen), ("Verifier", ver)):
        if is_aggregator_profile(prof) and infer_underlying_vendor(prof) is None:
            raise CrossVendorViolationError(
                f"{role} profile ({prof.name}) wraps a multi-provider aggregator ({prof.cli_bin or prof.vendor}) "
                "without a pinned underlying model vendor; configure explicit vendor or --model <vendor>/<model> "
                "in v3-router.toml so cross-vendor isolation can be verified."
            )
    if identities_conflict(canonical_profile_identity(gen), ver):
        raise CrossVendorViolationError(
            f"Generator ({gen.name}) and Verifier ({ver.name}) share upstream identity "
            "by model, endpoint or binary. Cross-vendor isolation is mandatory."
        )
    return gen, ver


_MAX_SAFE_TOKEN_INT = 10**15


def _clamp_nonneg_tok_int(v: int) -> int:
    return 0 if v < 0 else (_MAX_SAFE_TOKEN_INT if v > _MAX_SAFE_TOKEN_INT else v)


def estimate_cost_usd(profile: ModelProfile, input_tokens: int, output_tokens: int, *, cached_input_tokens: int = 0) -> float:
    if not (math.isfinite(profile.input_usd_per_1m) and math.isfinite(profile.output_usd_per_1m)):
        raise RouterError(f"profile {profile.name!r} has non-finite pricing")
    if profile.input_usd_per_1m < 0 or profile.output_usd_per_1m < 0:
        raise RouterError(f"profile {profile.name!r} has negative pricing")
    cached_rate = profile.input_usd_per_1m
    if profile.cached_input_usd_per_1m is not None:
        if not math.isfinite(profile.cached_input_usd_per_1m) or profile.cached_input_usd_per_1m < 0:
            raise RouterError(f"profile {profile.name!r} has invalid cached_input_usd_per_1m")
        cached_rate = profile.cached_input_usd_per_1m
    tot_in = _clamp_nonneg_tok_int(int(input_tokens))
    cached_in = min(tot_in, _clamp_nonneg_tok_int(int(cached_input_tokens)))
    uncached_in = tot_in - cached_in
    in_cost = (uncached_in / 1_000_000.0) * profile.input_usd_per_1m + (cached_in / 1_000_000.0) * cached_rate
    out_cost = (_clamp_nonneg_tok_int(int(output_tokens)) / 1_000_000.0) * profile.output_usd_per_1m
    return round(in_cost + out_cost, 6)


def estimate_max_reservation_usd(profile: ModelProfile, *, max_input_tokens: int = 80_000, max_output_tokens: int = 16_000) -> float:
    """Conservative upper-bound USD reservation before dispatching an attempt (covers cached_input_usd_per_1m too)."""
    if profile.reservation_usd is not None and profile.adapter in ("cli", "handoff"):
        if not math.isfinite(profile.reservation_usd) or profile.reservation_usd <= 0:
            raise RouterError("invalid CLI reservation")
        return profile.reservation_usd
    base_est = estimate_cost_usd(profile, max_input_tokens, max_output_tokens)
    if profile.cached_input_usd_per_1m is not None and profile.cached_input_usd_per_1m > profile.input_usd_per_1m:
        cached_est = estimate_cost_usd(profile, max_input_tokens, max_output_tokens, cached_input_tokens=max_input_tokens)
        return max(base_est, cached_est)
    return base_est


def _executable_stamp(profile: ModelProfile) -> tuple[str, int, int]:
    cli_bin = profile.cli_bin
    if _protocol(profile) == "cursor" and cli_bin == "cursor-agent" and not shutil.which("cursor-agent") and shutil.which("agent"):
        cli_bin = "agent"
    binary = shutil.which(cli_bin) if cli_bin else None
    if binary:
        try:
            st = Path(binary).stat()
            return os.path.abspath(binary), st.st_size, st.st_mtime_ns
        except OSError:
            pass
    return "", 0, 0


def profile_fingerprint(profile: ModelProfile) -> str:
    # Pin resolved executable path and profile config while zeroing volatile (st_size, st_mtime_ns).
    # Keeping the 3-tuple shape `(abspath, 0, 0)` preserves 100% hash parity with v3.6.2 for all
    # non-CLI (`openai_compat` / `handoff`) profiles where `_executable_stamp` is `("", 0, 0)`.
    obj = {"profile": profile.to_dict(), "binary": (_executable_stamp(profile)[0], 0, 0)}
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def legacy_v362_profile_fingerprint(profile: ModelProfile) -> str:
    """Exact v3.6.2 fingerprint including `(abspath, st_size, st_mtime_ns)` for seamless upgrade verification."""
    obj = {"profile": profile.to_dict(), "binary": _executable_stamp(profile)}
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def profile_matches_fingerprint(profile: ModelProfile, expected_hash: str | None) -> bool:
    """Return True if `expected_hash` matches either the v3.6.3 path-pinned fingerprint or v3.6.2 legacy seal."""
    if not expected_hash:
        return False
    cur = profile_fingerprint(profile)
    if expected_hash == cur:
        return True
    return expected_hash == legacy_v362_profile_fingerprint(profile)


def effective_sealed_profile_hash(profile: ModelProfile, *sealed_candidates: str | None) -> str:
    """Return the first non-empty sealed hash if `profile` legitimately matches it (including v3.6.2 legacy seals),
    otherwise return the current `profile_fingerprint(profile)` so CAS mismatches still fail closed.
    """
    cur = profile_fingerprint(profile)
    for cand in sealed_candidates:
        if cand:
            return cand if profile_matches_fingerprint(profile, cand) else cur
    return cur


@lru_cache(maxsize=16)
def _probe_claude_logged_in(stamp: tuple[str, int, int], config_dir: str) -> bool:
    if not stamp[0]:
        return False
    env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG", "TMPDIR") if key in os.environ}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    try:
        proc = subprocess.run(
            [stamp[0], "auth", "status"],
            timeout=3,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    raw = (proc.stdout or "").strip()
    if not raw.startswith("{"):
        return True
    try:
        data = json.loads(raw)
    except ValueError:
        return True
    if isinstance(data, dict) and data.get("loggedIn") is False:
        return False
    return True


def is_claude_cli_logged_in(claude_bin: str | None = None) -> bool:
    """Fast 0-token check returning False ONLY when `claude auth status` reports `loggedIn: false` and no API key is set."""
    if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
        return True
    raw_bin = (claude_bin or "claude").strip()
    resolved = raw_bin if ("/" in raw_bin and Path(raw_bin).is_file()) else shutil.which(raw_bin)
    if not resolved:
        return False
    try:
        st = Path(resolved).stat()
        stamp = (os.path.abspath(resolved), st.st_size, st.st_mtime_ns)
    except OSError:
        return False
    return _probe_claude_logged_in(stamp, (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip())


_HELP_REQUIRED = {
    "claude": ("--print", "--model", "--output-format"),
    "codex": ("--json", "--model", "--sandbox"),
    "opencode": ("--format", "--model"),
    "agy": ("--print", "--model", "--output-format", "--sandbox"),
    "qoder": ("--print", "--model", "--output-format", "--permission-mode"),
    "qwen": ("--prompt", "--model", "--output-format", "--approval-mode"),
    "kimi": ("--prompt", "--model", "--output-format"),
    "mcode": ("--output-format",),
    "cursor": ("--print", "--output-format", "--workspace"),
    "t3": ("--provider", "--model", "--json"),
    "aider": ("--model", "--message"),
    "dsh": ("--profile",),
}


@lru_cache(maxsize=64)
def _probe(stamp: tuple[str, int, int], protocol: str, t3_home: str | None = None) -> str:
    if not stamp[0] or protocol not in _HELP_REQUIRED:
        return ""
    sub = {"codex": ["exec"], "mcode": ["exec"], "opencode": ["run"], "t3": ["thread", "start"]}.get(protocol, [])
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TMPDIR") if key in os.environ}
    # The npm launcher selects its installed runtime by T3CODE_HOME, even for --help.
    if protocol == "t3" and t3_home:
        env["T3CODE_HOME"] = t3_home
    try:
        proc = subprocess.run([stamp[0], *sub, "--help"], timeout=8, capture_output=True,
                              text=True, errors="replace", stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout + proc.stderr) if proc.returncode == 0 else ""


def supports_tool_free(profile: ModelProfile) -> bool:
    return profile.adapter == "openai_compat" and profile_allowed_for_budget_policy(profile, "hard")


def profile_allowed_for_budget_policy(profile: ModelProfile, budget_policy: str = "hard") -> bool:
    if budget_policy not in ("hard", "soft", "observe"):
        return False
    if budget_policy == "observe":
        return profile.adapter in ("openai_compat", "cli", "handoff")
    if profile.adapter == "openai_compat":
        if profile.reservation_usd is not None:
            return False
        if profile_is_paid(profile):
            return True
        return (profile.tier == "local" and not profile.api_key_env
                and _is_valid_http_url(profile.base_url)
                and urllib.parse.urlsplit(profile.base_url).hostname in ("127.0.0.1", "localhost", "::1"))
    if not profile_is_paid(profile) or profile.adapter not in ("cli", "handoff"):
        return False
    if budget_policy == "soft":
        return True
    # A flag being present in --help does not prove a provider-side ceiling.
    # Until a CLI can demonstrate hard enforcement, it requires explicit soft authorization.
    return False


def profile_issue(profile: ModelProfile, role: str) -> str:
    try:
        estimate_max_reservation_usd(profile)
    except RouterError as exc:
        return str(exc)
    if role not in ("worker", "generator", "planner", "reviewer", "verifier", "review", "replan", "handoff"):
        return "unknown role"
    if role in ("planner", "reviewer", "verifier", "review", "replan") and not supports_tool_free(profile):
        return "tool-free role requires a compatible HTTP profile"
    if profile.adapter == "handoff":
        return "" if role == "handoff" else "interactive handoff required"
    if role == "handoff":
        return "not a handoff profile"
    if role in ("worker", "generator") and profile.tool_mode != "tools":
        return "text-only worker cannot edit"
    if profile.adapter == "openai_compat":
        if not _is_valid_http_url(profile.base_url):
            return "invalid base_url"
        if profile.protocol not in ("", "chat_completions") or profile.base_url.rstrip("/").endswith("/responses"):
            return "unsupported protocol: Chat Completions required"
        if profile.max_tokens_param not in ("max_tokens", "max_completion_tokens"):
            return "unsupported output limit parameter"
    elif profile.adapter == "cli":
        if not profile.cli_bin or Path(profile.cli_bin).name in ("cc", "gpt"):
            return "missing or ambiguous executable"
        if profile.transport not in ("", "stdin", "argv"):
            return "invalid prompt transport"
        protocol = _protocol(profile)
        if protocol not in _HELP_REQUIRED:
            return "unsupported CLI protocol; declare an existing protocol"
        if protocol == "opencode" and not re.fullmatch(r"[^/\s]+/[^\s]+", _model(profile)):
            return "OpenCode requires provider/model"
        if protocol == "dsh" and (profile.model != "deepseek-harness" or "--profile" not in profile.cli_args):
            return "unverified dsh profile or model override"
        if protocol == "t3" and profile.cli_args:
            return "T3 uses provider and model, not cli_args"
        if protocol == "t3" and not profile.provider:
            return "T3 requires provider and model"
        args = _model_args(profile.cli_args)
        if len(args) > 1 or (args and profile.model not in ("", "router-auto", "default",
                                                             "opencode-default", "aider-default", *args)):
            return "conflicting model selection"
        if any(arg in ("plan", "--plan", "--read-only", "read-only") or arg.endswith("=plan")
               for arg in profile.cli_args):
            return "plan mode cannot edit files"
    else:
        return "unsupported adapter"
    if not _model(profile) or not infer_underlying_vendor(profile):
        return "missing upstream model binding"
    if not profile_allowed_for_budget_policy(profile, "soft"):
        return "missing paid rates or local proof"
    return ""


def check_profile_readiness(profile: ModelProfile, *, role: str = "worker", budget_policy: str | None = None) -> dict[str, Any]:
    """Separate installed, configured, usable and real-run certification."""
    protocol = _protocol(profile)
    stamp = _executable_stamp(profile)
    hard = profile_allowed_for_budget_policy(profile)
    reason = profile_issue(profile, role)
    state = "blocked" if reason else "ready"
    if profile.adapter == "handoff" and role != "handoff":
        state = "interactive"
    elif profile.adapter == "cli" and not stamp[0]:
        state, reason = "missing", f"CLI binary not found: {profile.cli_bin}"
    elif profile.adapter == "cli" and not reason and protocol in _HELP_REQUIRED:
        t3_home = (os.getenv("T3CODE_HOME")
                   if protocol == "t3" and "T3CODE_HOME" in profile.passthrough_env else None)
        help_text = _probe(stamp, protocol, t3_home)
        missing = [flag for flag in _HELP_REQUIRED[protocol] if flag not in help_text]
        if missing:
            reason, state = "unverified CLI options: " + ", ".join(missing), "unverified"
    if not reason and profile.api_key_env and not os.getenv(profile.api_key_env):
        state, reason = "blocked", f"missing required API key env var: {profile.api_key_env}"
    if not reason and budget_policy and not profile_allowed_for_budget_policy(profile, budget_policy):
        state, reason = "blocked", f"unsupported {budget_policy} budget policy"
    roles = ["worker"] if profile.tool_mode == "tools" else []
    if supports_tool_free(profile):
        roles += ["planner", "reviewer"]
    if profile.adapter == "handoff":
        roles = ["handoff"]
    return {
        "name": profile.name, "adapter": profile.adapter, "protocol": protocol,
        "ready": not reason, "detail": reason or "configured, live validation required",
        "state": state, "roles": roles, "hard_budget": hard, "live_verified": False,
        "upstream": infer_underlying_vendor(profile), "fingerprint": profile_fingerprint(profile),
        "transport": _transport(profile), "requested_model": _model(profile),
        "workspace": "isolated_worktree",
        "usage": ("reserved" if protocol == "t3" or profile.adapter == "handoff"
                  else ("chat_usage" if profile.adapter == "openai_compat" else protocol + "_events")),
        "cancellation": ("manual" if protocol == "t3" or profile.adapter == "handoff"
                         else ("deadline" if profile.adapter == "openai_compat" else "process_group")),
        "recovery": "thread" if protocol == "t3" else ("handoff" if profile.adapter == "handoff" else "checkpoint"),
    }


def _transport(profile: ModelProfile) -> str:
    if profile.adapter != "cli":
        return profile.adapter
    return profile.transport or ("stdin" if _protocol(profile) in ("codex", "claude", "t3") or "-" in profile.cli_args else "argv")


def dispatch_profile(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    system_prompt: str = "",
    timeout_sec: int = 600,
    enable_tools: bool = True,
    max_budget_usd: float | None = None,
    enforce_budget_cap: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    http_opener: Callable[..., Any] = urllib.request.urlopen,
    progress_callback: Callable[[], bool] | None = None,
    attempt_id: str = "",
    session_path: Path | None = None,
    scratch_dir: Path | None = None,
    resume_session_id: str | None = None,
    retry_strategy: str | None = None,
) -> ExecutionResult:
    """Execute a prompt against either a CLI coding tool or an OpenAI-compatible HTTP endpoint."""
    role = "worker" if enable_tools else "planner"
    issue = profile_issue(profile, role)
    if not issue and profile.adapter == "cli" and runner is subprocess.run:
        status = check_profile_readiness(profile, role=role)
        issue = "" if status["ready"] else status["detail"]
    if issue:
        return ExecutionResult(False, "", 4, profile.name, profile.model, error=issue, actual_usd=0., dispatched=False)
    if profile.adapter == "cli":
        cli_prompt = f"{system_prompt.rstrip()}\n\n{prompt}" if system_prompt else prompt
        if _protocol(profile) == "t3":
            from .t3_worker import run_thread
            return run_thread(profile, cwd=cwd, attempt_id=attempt_id, session_path=session_path, prompt=cli_prompt,
                              timeout_sec=timeout_sec, max_budget_usd=max_budget_usd, runner=runner,
                              resume_session_id=resume_session_id, retry_strategy=retry_strategy)
        return _dispatch_cli(
            profile,
            progress_callback=progress_callback,
            prompt=cli_prompt,
            cwd=cwd,
            timeout_sec=timeout_sec,
            runner=runner,
            max_budget_usd=max_budget_usd,
            scratch_dir=scratch_dir,
            resume_session_id=resume_session_id,
            retry_strategy=retry_strategy,
        )
    if profile.adapter == "openai_compat":
        return _dispatch_openai_compat(
            profile,
            prompt=prompt,
            cwd=cwd,
            system_prompt=system_prompt,
            timeout_sec=timeout_sec,
            http_opener=http_opener,
            enable_tools=enable_tools,
            max_budget_usd=max_budget_usd,
            enforce_budget_cap=enforce_budget_cap,
            progress_callback=progress_callback,
            scratch_dir=scratch_dir,
        )
    raise RouterError(f"unsupported adapter: {profile.adapter}")


def resume_t3(
    profile: ModelProfile, *, cwd: Path, attempt_id: str, session_path: Path,
    timeout_sec: float = 600, max_budget_usd: float | None = None, runner: Callable = subprocess.run,
) -> ExecutionResult:
    from .t3_worker import run_thread
    return run_thread(profile, cwd=cwd, attempt_id=attempt_id, session_path=session_path, prompt=None,
                      timeout_sec=timeout_sec, max_budget_usd=max_budget_usd, runner=runner)


def _scrubbed_worker_env(profile: ModelProfile, *, scratch_dir: Path | None = None) -> dict[str, str]:
    """Build a scrubbed environment for CLI workers (no Kapi DB/Oracle/unrelated secrets, preserving safe toolchain caches)."""
    safe_keys = (
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TERM",
        "TMPDIR",
        "SSH_AUTH_SOCK",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        # Non-secret developer toolchain & browser cache paths (never credential config dirs)
        "GOPATH",
        "GOMODCACHE",
        "NPM_CONFIG_CACHE",
        "PNPM_HOME",
        "UV_CACHE_DIR",
        "VIRTUAL_ENV",
        "PLAYWRIGHT_BROWSERS_PATH",
        "XDG_CACHE_HOME",
    )
    env = {k: os.environ[k] for k in safe_keys if k in os.environ}
    env["KAPI_INTERNAL_SUBPROCESS"] = "worker"
    if (os.environ.get("KAPI_ALLOW_DOCKER") or "").strip().lower() in ("1", "true", "yes") and "DOCKER_HOST" in os.environ:
        env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
    if profile.api_key_env and not profile.api_key_env.startswith(_INTERNAL_ENV_PREFIXES) and profile.api_key_env in os.environ:
        env[profile.api_key_env] = os.environ[profile.api_key_env]
    for extra_key in profile.passthrough_env:
        if extra_key and not extra_key.startswith(_INTERNAL_ENV_PREFIXES) and extra_key in os.environ:
            env[extra_key] = os.environ[extra_key]
    if scratch_dir is not None:
        resolved_scratch = str(scratch_dir.resolve())
        env["KAPI_SCRATCH_DIR"] = resolved_scratch
        env["TMPDIR"] = resolved_scratch
    return env


def _cli_requests_json_output(cli_args: tuple[str, ...]) -> bool:
    opt_args = cli_args[: cli_args.index("--")] if "--" in cli_args else cli_args
    for idx, arg in enumerate(opt_args):
        if arg in ("--json", "--format=json", "--output-format=json", "--output-format=stream-json"):
            return True
        if arg in ("--output-format", "--format", "-o") and idx + 1 < len(opt_args) and opt_args[idx + 1] in ("json", "stream-json"):
            return True
    return False




def _safe_pos_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        return 0
    return min(val, cli_events._MAX_SAFE_TOKEN_INT)


def _safe_pos_usd(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        return None
    return min(f, float(cli_events._MAX_SAFE_COST_USD))


def _cli_stream_has_generated_activity(protocol: str, raw_out: str, decoded: Any | None = None) -> tuple[bool, bool, bool]:
    """Return (has_text_output, has_tool_activity, has_any_generation_activity)."""
    has_out = False
    has_tool = False
    has_act = False
    if raw_out:
        for raw_line in cli_events.split_jsonl_lines(raw_out):
            s = raw_line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "").strip().lower()
            if ev.get("is_error") is True or ev_type in ("error", "turn.failed", "system", "thread.started", "session.started", "session.created"):
                continue
            if protocol == "claude":
                from .provider_outcome import is_claude_api_error_assistant_event

                if is_claude_api_error_assistant_event(ev):
                    continue
            if ev_type in ("tool_use", "tool_call", "command_execution", "item.started", "item.completed"):
                has_tool = True
                has_act = True
            elif ev_type in ("assistant", "message", "text", "turn.completed", "result"):
                has_act = True
                if ev.get("text") or ev.get("content") or ev.get("message") or ev.get("result"):
                    has_out = True
    return has_out, has_tool, has_act


def _extract_cli_billing(
    profile: ModelProfile,
    raw_out: str,
    est_in: int,
    est_out: int,
    decoded: Any | None = None,
    *,
    _packing_ub_box: list[float] | None = None,
) -> tuple[int, int, int, float | None, float]:
    """Observational CLI usage & cost extractor (v2.0 slimmed telemetry).

    Returns ``(input_tokens, output_tokens, cached_input_tokens, exact_cost_or_None, min_known_cost)``.
    """
    if decoded is None:
        decoded = cli_events.decode(_protocol(profile), raw_out)
    records = [b for b in (getattr(decoded, "billing", None) or ()) if isinstance(b, dict)]
    if not records:
        if _cli_requests_json_output(profile.cli_args) and profile_is_paid(profile):
            return est_in, est_out, 0, None, 0.0
        if profile.reservation_usd is not None:
            return est_in, est_out, 0, None, 0.0
        return est_in, est_out, 0, (None if profile_is_paid(profile) else 0.0), 0.0

    total_in = 0
    total_out = 0
    total_cached = 0
    explicit_usd_sum = 0.0
    saw_explicit_usd = False
    saw_token_usage = False

    for rec in records:
        for ck in ("total_cost_usd", "cost_usd", "cost"):
            u = _safe_pos_usd(rec.get(ck))
            if u is not None:
                explicit_usd_sum += u
                saw_explicit_usd = True
                break
        usage = rec.get("usage")
        if isinstance(usage, dict):
            in_t = _safe_pos_int(usage.get("input_tokens") if "input_tokens" in usage else usage.get("prompt_tokens"))
            out_t = _safe_pos_int(usage.get("output_tokens") if "output_tokens" in usage else usage.get("completion_tokens"))
            cached_t = _safe_pos_int(
                usage.get("cached_input_tokens")
                if "cached_input_tokens" in usage
                else (usage.get("cache_read_input_tokens") if "cache_read_input_tokens" in usage else usage.get("prompt_cache_hit_tokens"))
            )
            if cached_t == 0 and isinstance(usage.get("prompt_tokens_details"), dict):
                cached_t = _safe_pos_int(usage["prompt_tokens_details"].get("cached_tokens"))
            if cached_t == 0 and isinstance(usage.get("input_tokens_details"), dict):
                cached_t = _safe_pos_int(usage["input_tokens_details"].get("cached_tokens"))
            if in_t > 0 or out_t > 0 or cached_t > 0:
                saw_token_usage = True
            total_in += in_t
            total_out += out_t
            total_cached += min(cached_t, in_t) if in_t > 0 else cached_t

    final_in = total_in if saw_token_usage else est_in
    final_out = total_out if saw_token_usage else est_out
    final_cached = total_cached if saw_token_usage else 0

    token_usd = (
        estimate_cost_usd(profile, final_in, final_out, cached_input_tokens=final_cached)
        if saw_token_usage and (profile.input_usd_per_1m > 0 or profile.output_usd_per_1m > 0)
        else 0.0
    )
    min_known = round(max(explicit_usd_sum if saw_explicit_usd else 0.0, token_usd), 6)

    if (profile.reservation_usd is not None or getattr(decoded, "delegation_seen", False) or bool(getattr(decoded, "children", None))):
        return final_in, final_out, final_cached, None, min_known
    if saw_explicit_usd:
        return final_in, final_out, final_cached, round(max(explicit_usd_sum, token_usd), 6), min_known
    if saw_token_usage:
        return final_in, final_out, final_cached, round(token_usd, 6), min_known
    return final_in, final_out, final_cached, (None if profile_is_paid(profile) else 0.0), min_known


def _model_matches(profile: ModelProfile, actual: str) -> bool:
    expected = _model(profile).split("/")[-1].lower()
    observed = actual.split("/")[-1].lower()
    # Providers can report a dated release for a configured stable slug.
    return observed == expected or bool(re.fullmatch(re.escape(expected) + r"-(?:\d{8}|\d{4}-\d{2}-\d{2})", observed))


def _cli_streams_startup_events(profile: ModelProfile) -> bool:
    """Return True ONLY for profiles whose CLI emits incremental JSONL/stream-json events before turn exit.

    Buffered single-blob `--output-format json` profiles (e.g. `agy`, `agy-claude`, `qoder`, `qwen`)
    stay silent until completion and MUST NOT be armed with the startup-stall watchdog.
    """
    args = tuple(profile.cli_args or ())
    opt_end = args.index("--") if "--" in args else len(args)
    opt_args = args[:opt_end]
    for idx, arg in enumerate(opt_args):
        if arg in ("--output-format=stream-json", "--format=stream-json"):
            return True
        if arg in ("--output-format", "--format", "-o") and idx + 1 < len(opt_args) and opt_args[idx + 1] == "stream-json":
            return True
        if arg == "--json" and (profile.protocol == "codex" or Path(profile.cli_bin).name == "codex"):
            return True
    return False


def _hermetic_worktree_fingerprint(cwd: Path) -> tuple[str, str, tuple[tuple[str, int, int], ...]] | None:
    """Content-sensitive, hermetic Git worktree fingerprint (HEAD + diff SHA-256 + untracked file stats).

    Uses a minimal environment and disables Git hooks/fsmonitor so untrusted worker-controlled
    repositories cannot execute arbitrary commands or leak daemon credentials during probes.
    """
    safe_env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")
        if k in os.environ
    }
    safe_env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    git_base = [
        "git",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false",
    ]
    try:
        p_head = subprocess.run(
            [*git_base, "rev-parse", "HEAD"],
            cwd=str(cwd),
            env=safe_env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if p_head.returncode != 0:
            return None
        p_diff = subprocess.run(
            [*git_base, "diff", "HEAD", "--binary"],
            cwd=str(cwd),
            env=safe_env,
            capture_output=True,
            timeout=3,
            check=False,
        )
        if p_diff.returncode != 0:
            return None
        p_untracked = subprocess.run(
            [*git_base, "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=str(cwd),
            env=safe_env,
            capture_output=True,
            timeout=3,
            check=False,
        )
        if p_untracked.returncode != 0:
            return None
        diff_digest = hashlib.sha256(p_diff.stdout or b"").hexdigest()
        untracked_stats: list[tuple[str, int, int]] = []
        raw_paths = [p.decode("utf-8", errors="surrogateescape") for p in (p_untracked.stdout or b"").split(b"\x00") if p]
        for rel in sorted(raw_paths):
            full = cwd / rel
            try:
                st = full.lstat()
                untracked_stats.append((rel, int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                untracked_stats.append((rel, -1, -1))
        return (p_head.stdout.strip(), diff_digest, tuple(untracked_stats))
    except (OSError, subprocess.SubprocessError):
        return None


def _dispatch_cli(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    progress_callback: Callable[[], bool] | None = None,
    max_budget_usd: float | None = None,
    scratch_dir: Path | None = None,
    resume_session_id: str | None = None,
    retry_strategy: str | None = None,
) -> ExecutionResult:
    if not profile.cli_bin:
        raise RouterError(f"profile {profile.name!r} missing cli_bin")
    protocol = _protocol(profile)
    cli_bin = profile.cli_bin
    if protocol == "cursor" and cli_bin == "cursor-agent" and not shutil.which("cursor-agent") and shutil.which("agent"):
        cli_bin = "agent"
    cmd = [cli_bin, *profile.cli_args]
    if protocol in _HELP_REQUIRED and protocol != "dsh" and not _model_args(profile.cli_args):
        if not (protocol == "cursor" and (not profile.model or profile.model == "auto")):
            offset = 2 if protocol in ("codex", "opencode", "mcode") else 1
            cmd[offset:offset] = ["--model", profile.model]
    if protocol == "cursor" and "--workspace" not in cmd:
        cmd[1:1] = ["--workspace", str(cwd.resolve())]
    codex_warm = bool(protocol == "codex" and resume_session_id and retry_strategy == "warm_resume" and len(cmd) >= 2 and cmd[1] == "exec" and "resume" not in cmd[2:4])
    if protocol == "codex":
        from ..engines import codex_disable_mcp_args

        mcp_flags = codex_disable_mcp_args(allow_env_allowlist=True)
        if mcp_flags:
            pos = cmd.index("-") if "-" in cmd else len(cmd)
            cmd[pos:pos] = mcp_flags
        if scratch_dir is not None:
            pos = cmd.index("-") if "-" in cmd else len(cmd)
            cmd[pos:pos] = ["--add-dir", str(scratch_dir.resolve())]
        if codex_warm:
            # codex-cli 0.179+: --sandbox and --add-dir belong on parent `codex exec`, BEFORE `resume <sid>`
            parent_flags: list[str] = []
            resume_flags: list[str] = []
            i = 2
            while i < len(cmd):
                tok = cmd[i]
                if tok in ("--sandbox", "-s", "--add-dir") and i + 1 < len(cmd):
                    parent_flags.extend([tok, cmd[i + 1]])
                    i += 2
                elif tok.startswith(("--sandbox=", "--add-dir=")):
                    parent_flags.append(tok)
                    i += 1
                elif tok in ("--subagents", "--no-subagents"):
                    i += 1
                else:
                    resume_flags.append(tok)
                    i += 1
            cmd = [cmd[0], cmd[1], *parent_flags, "resume", str(resume_session_id), *resume_flags]
    elif resume_session_id and retry_strategy == "warm_resume":
        if protocol == "claude" and "--resume" not in cmd:
            cmd[1:1] = ["--resume", resume_session_id]
        elif protocol == "agy" and "--resume" not in cmd:
            idx = cmd.index("--print") if "--print" in cmd else 1
            cmd[idx:idx] = ["--resume", resume_session_id]
        elif protocol == "mcode" and "--session" not in cmd:
            idx = 2 if (len(cmd) >= 2 and cmd[1] == "exec") else 1
            cmd[idx:idx] = ["--session", resume_session_id]
        elif protocol == "cursor" and "--resume" not in cmd:
            cmd[1:1] = ["--resume", resume_session_id]
    if protocol in ("claude", "agy") and scratch_dir is not None and "--add-dir" not in cmd:
        if "--" in cmd:
            opt_end_ad = cmd.index("--")
        elif protocol == "agy" and "--print" in cmd:
            opt_end_ad = cmd.index("--print")
        else:
            opt_end_ad = len(cmd)
        cmd[opt_end_ad:opt_end_ad] = ["--add-dir", str(scratch_dir.resolve())]
    if protocol == "opencode" and not _cli_requests_json_output(profile.cli_args):
        cmd[2:2] = ["--format", "json"]
        profile = replace(profile, cli_args=tuple(cmd[1:]))
    effective_max_budget: float | None = None
    if max_budget_usd is not None:
        raw_cap = float(max_budget_usd)
        effective_max_budget = raw_cap if math.isfinite(raw_cap) else 0.0
    if Path(profile.cli_bin).name == "claude":
        # Scan ALL --max-budget-usd flags BEFORE option terminator (--) so stricter caps are honored & clamped
        opt_end = cmd.index("--") if "--" in cmd else len(cmd)
        flag_indices: list[tuple[int, bool]] = []
        for i in range(opt_end):
            arg = cmd[i]
            if arg == "--max-budget-usd" and i + 1 < opt_end:
                flag_indices.append((i, False))
                try:
                    existing = float(cmd[i + 1])
                    if math.isfinite(existing) and existing >= 0:
                        effective_max_budget = (min(effective_max_budget, existing) if effective_max_budget is not None else existing)
                except ValueError:
                    pass
            elif arg.startswith("--max-budget-usd="):
                flag_indices.append((i, True))
                try:
                    existing = float(arg.split("=", 1)[1])
                    if math.isfinite(existing) and existing >= 0:
                        effective_max_budget = (min(effective_max_budget, existing) if effective_max_budget is not None else existing)
                except ValueError:
                    pass
        if effective_max_budget is not None and effective_max_budget >= 0:
            # Round DOWN (floor) to 6 decimal places so the CLI flag never exceeds the reserved cap
            floored = math.floor(effective_max_budget * 1_000_000.0) / 1_000_000.0
            effective_max_budget = floored
            cap_str = f"{floored:.6f}"
            for idx, is_eq in flag_indices:
                if is_eq:
                    cmd[idx] = f"--max-budget-usd={cap_str}"
                else:
                    cmd[idx + 1] = cap_str
            if not flag_indices and floored > 0:
                cmd[opt_end:opt_end] = ["--max-budget-usd", cap_str]

    if effective_max_budget is not None and profile_is_paid(profile):
        est_in_cost = (len(prompt.encode("utf-8", errors="replace")) / 1_000_000.0) * _max_input_usd_per_1m(profile)
        if effective_max_budget <= 0 or est_in_cost > effective_max_budget:
            cli_err = (
                f"prompt exceeds single-turn cli budget ceiling ({est_in_cost:.6f} > {effective_max_budget:.6f} USD)"
                if effective_max_budget > 0
                else f"cli dispatch budget cap reached ({est_in_cost:.6f} / {effective_max_budget:.6f} USD)"
            )
            return ExecutionResult(ok=False, output="", exit_code=1, provider=profile.name, model=profile.model, actual_usd=0.0, error=cli_err, dispatched=False)
    use_stdin = _transport(profile) == "stdin"
    if not use_stdin:
        cmd.append(prompt)
    baseline_fp: tuple[str, str, tuple[tuple[str, int, int], ...]] | None = None
    try:
        kwargs = dict(cwd=str(cwd), env=_scrubbed_worker_env(profile, scratch_dir=scratch_dir),
                      input=prompt if use_stdin else None, timeout=timeout_sec)
        if runner is subprocess.run:
            raw_startup_to = (os.environ.get("KAPI_WORKER_STARTUP_TIMEOUT_SEC") or "").strip()
            try:
                startup_timeout_sec = float(raw_startup_to) if raw_startup_to else 180.0
            except ValueError:
                startup_timeout_sec = 180.0
            fb_timeout: float | None = (
                startup_timeout_sec
                if (
                    _cli_streams_startup_events(profile)
                    and math.isfinite(startup_timeout_sec)
                    and startup_timeout_sec > 0
                    and startup_timeout_sec < float(timeout_sec)
                )
                else None
            )
            stall_check_fn: Callable[[], bool] | None = None
            if fb_timeout is not None:
                baseline_fp = _hermetic_worktree_fingerprint(cwd)
                if baseline_fp is None:
                    # Never arm startup-stall kill when worktree mutation cannot be verified!
                    fb_timeout = None
                else:
                    def _is_wt_unchanged() -> bool:
                        cur_fp = _hermetic_worktree_fingerprint(cwd)
                        return cur_fp is not None and cur_fp == baseline_fp
                    stall_check_fn = _is_wt_unchanged

            proc = cli_events.monitored_run(
                cmd,
                progress=progress_callback,
                first_byte_timeout=fb_timeout,
                stall_check=stall_check_fn,
                **kwargs,
            )
        else:
            proc = runner(cmd, capture_output=True, text=True, check=False, **kwargs)
    except cli_events.WorkerStartupStallError as exc:
        post_fp = _hermetic_worktree_fingerprint(cwd) if baseline_fp is not None else None
        confirmed_untouched = (
            baseline_fp is not None
            and post_fp is not None
            and post_fp == baseline_fp
            and not exc.stdout
            and not exc.stderr
        )
        if not confirmed_untouched:
            # Worktree mutated or output arrived in probe-to-kill race: route through conservative uncertain timeout!
            return ExecutionResult(
                ok=False,
                output=exc.stdout or "",
                usage_source="reserved",
                exit_code=124,
                provider=profile.name,
                model=profile.model,
                input_tokens=max(1, len(prompt.encode("utf-8")) // 4),
                output_tokens=max(0, len((exc.stdout or "").encode("utf-8")) // 4),
                actual_usd=None,
                known_usd=None,
                error=f"CLI execution timed out after {int(exc.timeout_sec)}s (startup watchdog post-check dirty)",
                uncertain=True,
                dispatched=True,
            )
        return ExecutionResult(
            ok=False,
            output="",
            usage_source="reserved",
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            input_tokens=0,
            output_tokens=0,
            actual_usd=None,
            known_usd=0.0,
            error=f"worker_startup_stall:{profile.name}_no_output_after_{int(exc.timeout_sec)}s",
            uncertain=False,
            dispatched=True,
        )
    except cli_events.LostLease as exc:
        started = bool(getattr(exc, "started", True))
        if not started:
            return ExecutionResult(False, "", 125, profile.name, profile.model, actual_usd=0.0, known_usd=0.0, error="progress_lease_lost", uncertain=True, dispatched=False)
        raw_ll_out = getattr(exc, "stdout", None)
        partial_out_ll = (raw_ll_out if isinstance(raw_ll_out, str) else (raw_ll_out.decode("utf-8", errors="replace") if isinstance(raw_ll_out, (bytes, bytearray)) else ""))
        est_in_ll = max(1, len(prompt.encode("utf-8")) // 4) if partial_out_ll else 0
        est_out_ll = max(0, len(partial_out_ll.encode("utf-8")) // 4) if partial_out_ll else 0
        partial_ll = (cli_events.decode(protocol, partial_out_ll) if (partial_out_ll and _cli_requests_json_output(profile.cli_args)) else cli_events.Reply())
        if partial_out_ll:
            est_in_ll, est_out_ll, cached_on_ll, _exact_on_ll, reported_ll_cost = _extract_cli_billing(profile, partial_out_ll, est_in_ll, est_out_ll, partial_ll)
        else:
            cached_on_ll = 0
            reported_ll_cost = 0.0
        has_known_ll = bool(partial_out_ll and (partial_ll.billing or reported_ll_cost > 0.0) and math.isfinite(reported_ll_cost) and reported_ll_cost >= 0.0)
        over_eff_ll = effective_max_budget is not None and reported_ll_cost > effective_max_budget + 1e-9
        actual_on_ll: float | None = (reported_ll_cost if (over_eff_ll and max_budget_usd is not None and reported_ll_cost > float(max_budget_usd) + 1e-9) else None)
        err_ll = (f"cli dispatch exceeded max_budget_usd ({reported_ll_cost:.6f} > {effective_max_budget:.6f})" if over_eff_ll else "progress_lease_lost")
        return ExecutionResult(
            ok=False,
            output=partial_out_ll,
            usage_source="reserved" if has_known_ll else "",
            exit_code=125,
            provider=profile.name,
            model=profile.model,
            input_tokens=est_in_ll,
            output_tokens=est_out_ll,
            cached_input_tokens=cached_on_ll,
            actual_usd=actual_on_ll,
            known_usd=float(reported_ll_cost) if has_known_ll else None,
            error=err_ll,
            uncertain=True,
            dispatched=True,
            identity_drift=any(not _model_matches(profile, actual) for actual in partial_ll.models),
        )
    except OSError:
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=127,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"CLI binary not found: {profile.cli_bin}",
            dispatched=False,
        )
    except subprocess.TimeoutExpired as exc:
        raw_to_out = exc.stdout if exc.stdout is not None else getattr(exc, "output", None)
        partial_out = (raw_to_out if isinstance(raw_to_out, str) else (bytes(raw_to_out).decode("utf-8", errors="replace") if isinstance(raw_to_out, (bytes, bytearray)) else ""))
        est_in = max(1, len(prompt.encode("utf-8")) // 4)
        est_out = max(0, len(partial_out.encode("utf-8")) // 4)
        partial = cli_events.decode(protocol, partial_out) if _cli_requests_json_output(profile.cli_args) else cli_events.Reply()
        est_in, est_out, cached_on_to, _exact_on_to, reported_cost = _extract_cli_billing(profile, partial_out, est_in, est_out, partial)
        over_eff = effective_max_budget is not None and reported_cost > effective_max_budget + 1e-9
        # A timed-out subprocess may have emitted incomplete billing; retain full reservation (None)
        # unless reported_cost strictly exceeds the full reservation cap.
        actual_on_timeout: float | None = (reported_cost if (over_eff and max_budget_usd is not None and reported_cost > float(max_budget_usd) + 1e-9) else None)
        err_msg = (f"cli dispatch exceeded max_budget_usd ({reported_cost:.6f} > {effective_max_budget:.6f})" if over_eff else f"CLI execution timed out after {timeout_sec}s")
        return ExecutionResult(
            ok=False,
            output=partial_out,
            usage_source="reserved",
            session_id=partial.session,
            turn_id=partial.turn_id,
            usage_limit_event=partial.usage_limit_event,
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            input_tokens=est_in,
            output_tokens=est_out,
            cached_input_tokens=cached_on_to,
            actual_usd=actual_on_timeout,
            known_usd=float(reported_cost)
            if ((partial.billing or reported_cost > 0.0) and math.isfinite(reported_cost) and reported_cost >= 0.0)
            else None,
            error=err_msg,
            uncertain=True,
            identity_drift=any(not _model_matches(profile, actual) for actual in partial.models),
        )

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").lower()
    safe_failure = cli_events.classify_provider_failure_text(err)
    est_in = max(1, len(prompt.encode("utf-8")) // 4)
    est_out = max(0, len(out.encode("utf-8")) // 4)
    structured = _cli_requests_json_output(profile.cli_args)
    decoded = cli_events.decode(protocol, out) if structured else cli_events.Reply(output=out)
    if (not safe_failure and proc.returncode != 0 and structured and (not decoded.failure or decoded.failure == "worker_reported_failure")):
        non_json_lines: list[str] = []
        whole_is_json = False
        if out:
            try:
                cli_events.loads_billing_json(out)
                whole_is_json = True
            except ValueError:
                whole_is_json = False
        if not whole_is_json:
            for raw_line in cli_events.split_jsonl_lines(out):
                stripped_line = raw_line.strip()
                if not stripped_line:
                    continue
                if stripped_line.startswith(("{", "[")):
                    try:
                        cli_events.loads_billing_json(stripped_line)
                        continue
                    except ValueError:
                        pass
                non_json_lines.append(stripped_line)
        if non_json_lines:
            safe_failure = cli_events.classify_provider_failure_text("\n".join(non_json_lines))
    packing_ub_box: list[float] = []
    est_in, est_out, cached_in, exact_cost, min_known_cost = _extract_cli_billing(profile, out, est_in, est_out, decoded, _packing_ub_box=packing_ub_box)
    drift = any(not _model_matches(profile, actual) for actual in decoded.models)
    if structured and not (decoded.output or decoded.billing or decoded.failure):
        decoded.failure = "missing_cli_result"

    # On non-zero CLI exit or structured failure event with JSON/JSONL output, a partial stream may have stopped before final billing
    if (proc.returncode != 0 or decoded.failure) and _cli_requests_json_output(profile.cli_args) and profile_is_paid(profile):
        exact_cost = None
    budget_err = ""
    if effective_max_budget is not None and min_known_cost > effective_max_budget + 1e-9:
        budget_err = f"cli dispatch exceeded max_budget_usd ({min_known_cost:.6f} > {effective_max_budget:.6f})"
    elif (effective_max_budget is not None and packing_ub_box and max(min_known_cost, packing_ub_box[0]) > effective_max_budget + 1e-9):
        budget_err = (f"cli dispatch exceeded max_budget_usd under uncertified bundle packing " f"({max(min_known_cost, packing_ub_box[0]):.6f} > {effective_max_budget:.6f})")
    # When exact_cost is None (ambiguous/incomplete billing), only substitute min_known_cost if it exceeds
    # the caller's full reservation cap (max_budget_usd); otherwise keep None so the store retains reserved_usd!
    actual_out_cost: float | None = (
        min_known_cost
        if (budget_err and (exact_cost is not None or (max_budget_usd is not None and min_known_cost > float(max_budget_usd) + 1e-9)))
        else exact_cost
    )
    ok = proc.returncode == 0 and not budget_err and not decoded.failure and not drift
    from . import provider_outcome as _provider_outcome

    cli_auth_code = (
        safe_failure
        if safe_failure in _provider_outcome.AUTH_FAILURE_CODES
        else (decoded.failure if decoded.failure in _provider_outcome.AUTH_FAILURE_CODES else "")
    )
    has_cli_out, has_cli_tool, has_cli_activity = _cli_stream_has_generated_activity(protocol, out, decoded)
    pre_inf_auth, ignore_init_model_drift = _provider_outcome.evaluate_pre_inference_auth_failure(
        protocol=protocol,
        ok=ok,
        budget_err=budget_err,
        cli_auth_code=cli_auth_code,
        structured=structured,
        raw_out=out,
        decoded=decoded,
        min_known_cost=min_known_cost,
        exact_cost=exact_cost,
        has_cli_out=has_cli_out,
        has_cli_tool=has_cli_tool,
        has_cli_activity=has_cli_activity,
        split_jsonl_lines=cli_events.split_jsonl_lines,
        loads_billing_json=cli_events.loads_billing_json,
        classify_text=cli_events.classify_provider_failure_text,
    )
    if pre_inf_auth and ignore_init_model_drift:
        drift = False
    elif drift:
        pre_inf_auth = False
    diag_tail = ""
    if not ok:
        from . import oracle as _oracle

        raw_diag = (proc.stderr or "").strip() or out
        if raw_diag:
            redacted_diag = _oracle._redact(raw_diag)
            diag_tail = " ".join(ln.strip() for ln in redacted_diag.splitlines()[-2:] if ln.strip())[:180]
    return ExecutionResult(
        ok=ok,
        output=decoded.output,
        usage_source=("zero_token_auth_error" if pre_inf_auth else ((protocol + ":usage") if exact_cost is not None else "reserved")),
        session_id=decoded.session,
        turn_id=decoded.turn_id,
        identity_drift=drift,
        exit_code=proc.returncode if ok else (proc.returncode or 1),
        provider=profile.name,
        model=profile.model,
        input_tokens=0 if pre_inf_auth else est_in,
        output_tokens=0 if pre_inf_auth else est_out,
        cached_input_tokens=0 if pre_inf_auth else cached_in,
        actual_usd=0.0 if pre_inf_auth else actual_out_cost,
        known_usd=(
            0.0
            if pre_inf_auth
            else (float(min_known_cost) if ((decoded.billing or min_known_cost > 0.0) and math.isfinite(min_known_cost) and min_known_cost >= 0.0) else None)
        ),
        provider_failure_code=cli_auth_code,
        pre_inference_auth_failure=pre_inf_auth,
        usage_limit_event=decoded.usage_limit_event,
        diagnostic_tail=diag_tail,
        error="" if ok else (budget_err or safe_failure or decoded.failure or f"exit_code={proc.returncode}"),
    )




def _dispatch_openai_compat(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    http_opener: Callable[..., Any],
    system_prompt: str = "",
    max_input_tokens: int = 80_000,
    max_tool_turns: int = 1,
    enable_tools: bool = False,
    max_budget_usd: float | None = None,
    enforce_budget_cap: bool = True,
    progress_callback: Callable[[], bool] | None = None,
    scratch_dir: Path | None = None,
) -> ExecutionResult:
    """Thin ToolFreeInference delegator (built-in HTTP coding tool loop permanently removed in v2.0)."""
    return _tool_free.dispatch_tool_free_openai_compat(
        profile,
        prompt=prompt,
        cwd=cwd,
        timeout_sec=timeout_sec,
        http_opener=http_opener,
        system_prompt=system_prompt,
        max_input_tokens=max_input_tokens,
        max_budget_usd=max_budget_usd,
        enforce_budget_cap=enforce_budget_cap,
        progress_callback=progress_callback,
    )
