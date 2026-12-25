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

import contextvars
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from . import cli_events, worker_commands

# Kapi-internal variables (and their legacy spelling) are never forwarded to model CLIs.
_INTERNAL_ENV_PREFIXES = (_legacy.ENV_PREFIX, _legacy.LEGACY_INTERNAL_ENV_PREFIX)


class RouterError(Exception):
    """Base error for routing / adapter execution."""


_STRICT_HTTP_TOOL_SCHEMA: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_STRICT_HTTP_TOOL_SCHEMA", default=False
)


@contextmanager
def strict_http_tool_schema(enabled: bool = True):
    token = _STRICT_HTTP_TOOL_SCHEMA.set(bool(enabled))
    try:
        yield
    finally:
        _STRICT_HTTP_TOOL_SCHEMA.reset(token)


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
        is_zero_cancel = (
            (not disp)
            and act is not None
            and not isinstance(act, bool)
            and isinstance(act, (int, float))
            and math.isfinite(float(act))
            and float(act) == 0.0
        )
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
        if (
            (not disp)
            and act is not None
            and not isinstance(act, bool)
            and isinstance(act, (int, float))
            and math.isfinite(float(act))
            and float(act) == 0.0
        ):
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
    identity_drift: bool = False
    known_usd: float | None = None
    provider_failure_code: str = ""
    pre_inference_auth_failure: bool = False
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
    "zcode": ModelProfile(
        name="zcode", vendor="zhipu", adapter="handoff", tier="mid", model="glm-5.4",
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "t3code": ModelProfile(
        name="t3code", vendor="t3", adapter="cli", tier="premium",
        model="", cli_bin="t3", protocol="t3", transport="stdin", passthrough_env=("T3CODE_HOME",),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    # --- Vendor-Agnostic Coding CLIs ---
    "claude": ModelProfile(
        name="claude",
        vendor="anthropic",
        adapter="cli",
        tier="premium",
        model="claude-sonnet-4-6",
        cli_bin="claude",
        cli_args=("-p", "--output-format", "json"),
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
        passthrough_env=(
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DEEPSEEK_API_KEY",
            "DASHSCOPE_API_KEY",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        ),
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
        candidates.extend(
            [
                _legacy.project_dir(Path.cwd()) / "v3-router.toml",
                _legacy.user_config_dir() / "v3-router.toml",
            ]
        )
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
            "kimicode": "kimi-code", "qwencode": "qwen-code", "t3": "t3code"}.get(name.lower(), name)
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


_AGGREGATOR_VENDORS = {"opencode", "aider", "qoder", "t3"}

_KNOWN_CANONICAL_VENDORS = {
    "deepseek",
    "alibaba",
    "openai",
    "anthropic",
    "xiaomi",
    "zhipu",
    "moonshot",
    "minimax",
    "local-ollama",
    "google",
}

_MODEL_VENDOR_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("deepseek",), "deepseek"),
    (("alibaba", "dashscope", "qwen", "tongyi"), "alibaba"),
    (("openai", "gpt-", "o1", "o3", "o4", "codex"), "openai"),
    (("anthropic", "claude"), "anthropic"),
    (("xiaomi", "mimo"), "xiaomi"),
    (("zhipu", "glm", "bigmodel", "zai", "z.ai"), "zhipu"),
    (("google", "gemini"), "google"),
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
    agg = is_aggregator_profile(profile)
    candidates = [c.lower() for c in _model_args(profile.cli_args)]
    m_name = profile.model.strip().lower()
    if m_name and m_name not in ("opencode-default", "aider-default", "default", profile.name.strip().lower()):
        candidates.append(m_name)
    for item in candidates:
        parts = [p for p in item.replace(":", "/").split("/") if p]
        for token in reversed(parts):
            canon = _canonicalize_vendor_token(token)
            if canon:
                return canon

    if agg and (not candidates or candidates[0] in ("auto", "router-auto", "default")):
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
    if (_canonicalize_vendor_token(gen[0]) or gen[0]) == ver[0]:
        return True
    return len(gen) >= 3 and bool(gen[2]) and gen[1:3] == ver[1:3]


def assert_cross_vendor(
    generator_name: str,
    verifier_name: str,
    profiles: dict[str, ModelProfile] | None = None,
) -> tuple[ModelProfile, ModelProfile]:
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


def _min_input_usd_per_1m(profile: ModelProfile) -> float:
    base = float(profile.input_usd_per_1m)
    if (
        profile.cached_input_usd_per_1m is not None
        and math.isfinite(profile.cached_input_usd_per_1m)
        and profile.cached_input_usd_per_1m >= 0.0
    ):
        return min(base, float(profile.cached_input_usd_per_1m))
    return base


def _min_positive_paid_rate(profile: ModelProfile) -> float:
    pos_rates = [
        float(r)
        for r in (profile.input_usd_per_1m, profile.output_usd_per_1m, profile.cached_input_usd_per_1m)
        if r is not None and math.isfinite(r) and float(r) > 0.0
    ]
    return min(pos_rates) if pos_rates else 0.0


_MAX_SAFE_TOKEN_INT = 10**15


def _is_safe_nonneg_tok_int(v: Any) -> bool:
    return type(v) is int and 0 <= v <= _MAX_SAFE_TOKEN_INT


def _is_oversized_pos_tok_num(v: Any) -> bool:
    return cli_events.is_oversized_pos_token_num(v)


def _clamp_nonneg_tok_int(v: int) -> int:
    if v < 0:
        return 0
    return _MAX_SAFE_TOKEN_INT if v > _MAX_SAFE_TOKEN_INT else v


def estimate_cost_usd(
    profile: ModelProfile,
    input_tokens: int,
    output_tokens: int,
    *,
    cached_input_tokens: int = 0,
) -> float:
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


def estimate_max_reservation_usd(
    profile: ModelProfile,
    *,
    max_input_tokens: int = 80_000,
    max_output_tokens: int = 16_000,
) -> float:
    """Conservative upper-bound USD reservation before dispatching an attempt (covers cached_input_usd_per_1m too)."""
    if profile.reservation_usd is not None and profile.adapter in ("cli", "handoff"):
        if not math.isfinite(profile.reservation_usd) or profile.reservation_usd <= 0:
            raise RouterError("invalid CLI reservation")
        return profile.reservation_usd
    base_est = estimate_cost_usd(profile, max_input_tokens, max_output_tokens)
    if profile.cached_input_usd_per_1m is not None and profile.cached_input_usd_per_1m > profile.input_usd_per_1m:
        cached_est = estimate_cost_usd(
            profile, max_input_tokens, max_output_tokens, cached_input_tokens=max_input_tokens
        )
        return max(base_est, cached_est)
    return base_est


def _executable_stamp(profile: ModelProfile) -> tuple[str, int, int]:
    binary = shutil.which(profile.cli_bin) if profile.cli_bin else None
    if binary:
        try:
            st = Path(binary).stat()
            return os.path.abspath(binary), st.st_size, st.st_mtime_ns
        except OSError:
            pass
    return "", 0, 0


def profile_fingerprint(profile: ModelProfile) -> str:
    # Resolve paths and inputs, never API key values.
    obj = {"profile": profile.to_dict(), "binary": _executable_stamp(profile)}
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


_HELP_REQUIRED = {
    "claude": ("--print", "--model", "--output-format"),
    "codex": ("--json", "--model", "--sandbox"),
    "opencode": ("--format", "--model"),
    "agy": ("--print", "--model", "--output-format", "--sandbox"),
    "qoder": ("--print", "--model", "--output-format", "--permission-mode"),
    "qwen": ("--prompt", "--model", "--output-format", "--approval-mode"),
    "kimi": ("--prompt", "--model", "--output-format"),
    "t3": ("--provider", "--model", "--json"),
    "aider": ("--model", "--message"),
    "dsh": ("--profile",),
}


@lru_cache(maxsize=64)
def _probe(stamp: tuple[str, int, int], protocol: str, t3_home: str | None = None) -> str:
    if not stamp[0] or protocol not in _HELP_REQUIRED:
        return ""
    sub = {"codex": ["exec"], "opencode": ["run"], "t3": ["thread", "start"]}.get(protocol, [])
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


def check_profile_readiness(
    profile: ModelProfile, *, role: str = "worker", budget_policy: str | None = None,
) -> dict[str, Any]:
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
                              timeout_sec=timeout_sec, max_budget_usd=max_budget_usd, runner=runner)
        return _dispatch_cli(
            profile,
            progress_callback=progress_callback,
            prompt=cli_prompt,
            cwd=cwd,
            timeout_sec=timeout_sec,
            runner=runner,
            max_budget_usd=max_budget_usd,
            scratch_dir=scratch_dir,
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


def _scrubbed_worker_env(
    profile: ModelProfile,
    *,
    scratch_dir: Path | None = None,
) -> dict[str, str]:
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


def _reconcile_mapping_nonneg_ints(
    usage: dict[str, Any], keys: tuple[str, ...]
) -> tuple[bool, bool, int, int]:
    """Reconcile equivalent integer token fields independently.

    Returns ``(has_key, exact_ok, floor_val, max_val)``:
    - ``exact_ok`` is True iff every present alias is a non-negative ``int`` and all agree.
    - ``floor_val`` preserves ``min(valid_ints)`` when every present alias is a non-negative ``int``
      or ``None`` (with at least one valid non-negative ``int``), else ``0``.
    - ``max_val`` preserves ``max(valid_ints)`` whenever any valid non-negative ``int`` is present.
    """
    dup_map = usage.get("_json_dup_keys") if isinstance(usage.get("_json_dup_keys"), dict) else {}
    present_keys = [k for k in keys if k in usage or isinstance(dup_map.get(k), list)]
    if not present_keys:
        return False, True, 0, 0
    vals: list[Any] = []
    all_raw_vals: list[Any] = []
    has_dup_key = False
    for k in present_keys:
        if isinstance(dup_map.get(k), list):
            has_dup_key = True
            all_raw_vals.extend(dup_map[k])
            dup_ints = [int(x) for x in dup_map[k] if _is_safe_nonneg_tok_int(x)]
            vals.append(max(dup_ints) if dup_ints else usage.get(k))
        elif k in usage:
            all_raw_vals.append(usage[k])
            vals.append(usage[k])
    if any(_is_oversized_pos_tok_num(v) for v in all_raw_vals):
        return True, False, _MAX_SAFE_TOKEN_INT, _MAX_SAFE_TOKEN_INT
    valid_ints = [int(v) for v in vals if _is_safe_nonneg_tok_int(v)]
    nones = sum(1 for v in vals if v is None)
    if len(valid_ints) == len(vals):
        distinct = set(valid_ints)
        if len(distinct) == 1 and not has_dup_key:
            v0 = valid_ints[0]
            return True, True, v0, v0
        return True, False, min(distinct), max(distinct)
    if valid_ints and (len(valid_ints) + nones == len(vals)):
        return True, False, min(valid_ints), max(valid_ints)
    return True, False, 0, (max(valid_ints) if valid_ints else 0)


def _reconcile_inclusive_cached_tokens(
    usage: dict[str, Any], *, max_in_tokens: int, has_in_floor: bool = True
) -> tuple[bool, bool, int, int, int]:
    """Validate inclusive cached-token & input-detail breakdowns.

    Returns ``(has_signal, ok, reconciled_cached_tokens, detail_min_in_tokens, all_in_max_tokens)``.
    """
    has_pt_details = "prompt_tokens_details" in usage
    pt_details = usage.get("prompt_tokens_details")
    has_in_details = "input_tokens_details" in usage
    in_details = usage.get("input_tokens_details")
    dup_map = usage.get("_json_dup_keys") if isinstance(usage.get("_json_dup_keys"), dict) else {}
    detail_dicts: list[dict[str, Any]] = []
    details_bad = False
    for has_k, val_k, name_k in (
        (has_pt_details, pt_details, "prompt_tokens_details"),
        (has_in_details, in_details, "input_tokens_details"),
    ):
        if isinstance(dup_map.get(name_k), list):
            details_bad = True
            for alt_d in dup_map[name_k]:
                if isinstance(alt_d, dict):
                    if bool(alt_d.get("_json_dup_conflict")):
                        details_bad = True
                    detail_dicts.append(alt_d)
                else:
                    details_bad = True
        elif has_k:
            if isinstance(val_k, dict):
                if bool(val_k.get("_json_dup_conflict")):
                    details_bad = True
                detail_dicts.append(val_k)
            else:
                details_bad = True
    supplied: list[Any] = []
    top_valid_by_key: list[int] = []
    has_oversized_top_incl = False
    for key in ("cached_input_tokens", "cached_tokens", "prompt_cache_hit_tokens"):
        if isinstance(dup_map.get(key), list):
            supplied.extend(dup_map[key])
            if any(_is_oversized_pos_tok_num(v) for v in dup_map[key]):
                has_oversized_top_incl = True
            vc = [
                (_MAX_SAFE_TOKEN_INT if _is_oversized_pos_tok_num(v) else _clamp_nonneg_tok_int(int(v)))
                for v in dup_map[key]
                if (type(v) is int and v >= 0) or _is_oversized_pos_tok_num(v)
            ]
            if vc:
                top_valid_by_key.append(max(vc))
        elif key in usage:
            supplied.append(usage[key])
            v_top = usage[key]
            if _is_oversized_pos_tok_num(v_top):
                has_oversized_top_incl = True
            if (type(v_top) is int and v_top >= 0) or _is_oversized_pos_tok_num(v_top):
                top_valid_by_key.append(
                    _MAX_SAFE_TOKEN_INT if _is_oversized_pos_tok_num(v_top) else _clamp_nonneg_tok_int(int(v_top))
                )
    top_incl_floor = min(top_valid_by_key) if top_valid_by_key else 0
    has_detail_subfields = False
    detail_min_in_tokens = 0
    seen_in_field_vals: dict[str, set[int]] = {}
    for d_obj in detail_dicts:
        d_dups = d_obj.get("_json_dup_keys") if isinstance(d_obj.get("_json_dup_keys"), dict) else {}
        if isinstance(d_dups.get("cached_tokens"), list):
            supplied.extend(d_dups["cached_tokens"])
        elif "cached_tokens" in d_obj:
            supplied.append(d_obj["cached_tokens"])
        sub_sum = 0
        for dk, dv in d_obj.items():
            if str(dk).startswith("_json_dup"):
                continue
            has_detail_subfields = True
            raw_cands = d_dups[dk] if isinstance(d_dups.get(dk), list) else [dv]
            if any(_is_oversized_pos_tok_num(x) for x in raw_cands):
                details_bad = True
            valid_cands = [
                (_MAX_SAFE_TOKEN_INT if _is_oversized_pos_tok_num(x) else _clamp_nonneg_tok_int(int(x)))
                for x in raw_cands
                if (type(x) is int and x >= 0) or _is_oversized_pos_tok_num(x)
            ]
            if len(valid_cands) != len(raw_cands) or len(set(valid_cands)) > 1:
                details_bad = True
            if valid_cands:
                sub_sum = _clamp_nonneg_tok_int(sub_sum + max(valid_cands))
                seen_in_field_vals.setdefault(str(dk), set()).update(valid_cands)
        if sub_sum > detail_min_in_tokens:
            detail_min_in_tokens = sub_sum
        if sub_sum > max_in_tokens:
            details_bad = True
    if any(len(vs) > 1 for vs in seen_in_field_vals.values()):
        details_bad = True
    if any(_is_oversized_pos_tok_num(v) for v in supplied):
        details_bad = True
    valid_supplied = [
        (_MAX_SAFE_TOKEN_INT if _is_oversized_pos_tok_num(v) else _clamp_nonneg_tok_int(int(v)))
        for v in supplied
        if (type(v) is int and v >= 0) or _is_oversized_pos_tok_num(v)
    ]
    eff_min_in_tokens = max(
        detail_min_in_tokens,
        _MAX_SAFE_TOKEN_INT if has_oversized_top_incl else (0 if has_in_floor else top_incl_floor),
    )
    all_in_max_tokens = max([eff_min_in_tokens, *valid_supplied], default=0)
    has_signal = details_bad or len(supplied) > 0 or has_detail_subfields
    if not has_signal:
        return False, True, 0, 0, 0
    if not details_bad and all(type(v) is int and 0 <= v <= max_in_tokens for v in supplied):
        distinct = {int(v) for v in supplied}
        if len(distinct) <= 1:
            rec_c = int(supplied[0]) if supplied else 0
            return True, True, rec_c, eff_min_in_tokens, all_in_max_tokens
    return True, False, 0, eff_min_in_tokens, all_in_max_tokens


def _reconcile_inclusive_output_details(
    usage: dict[str, Any],
    *,
    max_out_tokens: int,
    include_top_reasoning: bool = False,
) -> tuple[bool, bool, int]:
    """Validate inclusive completion/output token detail breakdowns against reported output tokens."""
    dup_map = usage.get("_json_dup_keys") if isinstance(usage.get("_json_dup_keys"), dict) else {}
    detail_dicts: list[dict[str, Any]] = []
    details_bad = False
    has_signal = False
    for name_k in ("completion_tokens_details", "output_tokens_details"):
        if isinstance(dup_map.get(name_k), list):
            has_signal = True
            details_bad = True
            for alt_d in dup_map[name_k]:
                if isinstance(alt_d, dict):
                    if bool(alt_d.get("_json_dup_conflict")):
                        details_bad = True
                    detail_dicts.append(alt_d)
                else:
                    details_bad = True
        elif name_k in usage:
            has_signal = True
            val_k = usage.get(name_k)
            if isinstance(val_k, dict):
                if bool(val_k.get("_json_dup_conflict")):
                    details_bad = True
                detail_dicts.append(val_k)
            else:
                details_bad = True
    max_detail_sum = 0
    seen_field_vals: dict[str, set[int]] = {}
    for d_obj in detail_dicts:
        d_dups = d_obj.get("_json_dup_keys") if isinstance(d_obj.get("_json_dup_keys"), dict) else {}
        d_sum = 0
        for dk, dv in d_obj.items():
            if str(dk).startswith("_json_dup"):
                continue
            raw_cands = d_dups[dk] if isinstance(d_dups.get(dk), list) else [dv]
            if any(_is_oversized_pos_tok_num(x) for x in raw_cands):
                details_bad = True
            valid_cands = [
                (_MAX_SAFE_TOKEN_INT if _is_oversized_pos_tok_num(x) else _clamp_nonneg_tok_int(int(x)))
                for x in raw_cands
                if (type(x) is int and x >= 0) or _is_oversized_pos_tok_num(x)
            ]
            if len(valid_cands) != len(raw_cands) or len(set(valid_cands)) > 1:
                details_bad = True
            if valid_cands:
                d_sum = _clamp_nonneg_tok_int(d_sum + max(valid_cands))
                seen_field_vals.setdefault(str(dk), set()).update(valid_cands)
        if d_sum > max_detail_sum:
            max_detail_sum = d_sum
    if any(len(vs) > 1 for vs in seen_field_vals.values()):
        details_bad = True
    top_keys = ("reasoning_output_tokens", "reasoning_tokens") if include_top_reasoning else ("reasoning_output_tokens",)
    for tk in top_keys:
        if tk in usage:
            has_signal = True
            tv = usage.get(tk)
            if not _is_safe_nonneg_tok_int(tv):
                details_bad = True
                if _is_oversized_pos_tok_num(tv):
                    max_detail_sum = _MAX_SAFE_TOKEN_INT
            else:
                max_detail_sum = max(max_detail_sum, int(tv))
                if "reasoning_tokens" in seen_field_vals and int(tv) not in seen_field_vals["reasoning_tokens"]:
                    details_bad = True
        if isinstance(dup_map.get(tk), list):
            has_signal = True
            distinct_top: set[int] = set()
            for alt_tv in dup_map[tk]:
                if not _is_safe_nonneg_tok_int(alt_tv):
                    details_bad = True
                    if _is_oversized_pos_tok_num(alt_tv):
                        max_detail_sum = _MAX_SAFE_TOKEN_INT
                else:
                    distinct_top.add(int(alt_tv))
                    max_detail_sum = max(max_detail_sum, int(alt_tv))
            if len(distinct_top) > 1:
                details_bad = True
    if not has_signal:
        return False, True, 0
    if details_bad or max_detail_sum > max_out_tokens:
        return True, False, max_detail_sum
    return True, True, max_detail_sum


def _cli_stream_has_generated_activity(
    protocol: str, raw_out: str, decoded: cli_events.Reply
) -> tuple[bool, bool, bool]:
    """Return ``(any_output_activity, per_step_zero_output_contradiction, has_unfinished_trailing_turn)``."""
    any_output = bool(isinstance(decoded.output, str) and decoded.output != "")
    per_step_contradiction = False
    pending_by_key: dict[Any, list[Any]] = {}
    seen_completed_keys: set[Any] = set()
    unassigned_epoch = 0
    current_open_key: Any = ("unassigned", 0)
    anon_idx_act = 0

    def _extract_unique_scope_str(
        containers: list[dict[str, Any]], key_names: tuple[str, ...]
    ) -> tuple[bool, bool, str | None]:
        found_any = False
        vals: list[str] = []
        for cont in containers:
            if not isinstance(cont, dict):
                continue
            c_dups = cont.get("_json_dup_keys") if isinstance(cont.get("_json_dup_keys"), dict) else {}
            for kn in key_names:
                if kn in cont:
                    found_any = True
                    v = cont.get(kn)
                    if not isinstance(v, str) or not v.strip():
                        return True, False, None
                    vals.append(v.strip())
                if isinstance(c_dups.get(kn), list):
                    found_any = True
                    for av in c_dups[kn]:
                        if not isinstance(av, str) or not av.strip():
                            return True, False, None
                        vals.append(av.strip())
        if not found_any:
            return False, True, None
        uniq = set(vals)
        if len(uniq) != 1:
            return True, False, None
        return True, True, next(iter(uniq))

    def _resolve_opencode_scope(ev_obj: dict[str, Any]) -> Any:
        nonlocal anon_idx_act
        ev_dups_s = ev_obj.get("_json_dup_keys") if isinstance(ev_obj.get("_json_dup_keys"), dict) else {}
        containers: list[dict[str, Any]] = [ev_obj]
        if isinstance(ev_obj.get("part"), dict):
            containers.append(ev_obj["part"])
        elif "part" in ev_obj and ev_obj.get("part") is not None:
            anon_idx_act += 1
            return ("bad", anon_idx_act)
        if isinstance(ev_dups_s.get("part"), list):
            for p_alt in ev_dups_s["part"]:
                if isinstance(p_alt, dict):
                    containers.append(p_alt)
                elif p_alt is not None:
                    anon_idx_act += 1
                    return ("bad", anon_idx_act)
        _, s_ok, s_val = _extract_unique_scope_str(containers, ("sessionID", "session_id"))
        _, m_ok, m_val = _extract_unique_scope_str(containers, ("messageID", "message_id"))
        if not s_ok or not m_ok:
            anon_idx_act += 1
            return ("bad", anon_idx_act)
        return (s_val, m_val)

    def _oc_merge_step_scope(cur_sc: Any, new_sc: Any) -> tuple[bool, Any]:
        if (isinstance(cur_sc, tuple) and cur_sc and cur_sc[0] == "bad") or (
            isinstance(new_sc, tuple) and new_sc and new_sc[0] == "bad"
        ):
            return False, new_sc
        c_sid, c_mid = cur_sc if isinstance(cur_sc, tuple) and len(cur_sc) == 2 else (None, None)
        n_sid, n_mid = new_sc if isinstance(new_sc, tuple) and len(new_sc) == 2 else (None, None)
        if c_sid is not None and n_sid is not None and c_sid != n_sid:
            return False, new_sc
        if c_mid is not None and n_mid is not None and c_mid != n_mid:
            return False, new_sc
        return True, (c_sid if c_sid is not None else n_sid, c_mid if c_mid is not None else n_mid)

    def _oc_finish_matches_step(step_sc: Any, fin_sc: Any) -> bool:
        if (isinstance(step_sc, tuple) and step_sc and step_sc[0] == "bad") or (
            isinstance(fin_sc, tuple) and fin_sc and fin_sc[0] == "bad"
        ):
            return False
        s_sid, s_mid = step_sc if isinstance(step_sc, tuple) and len(step_sc) == 2 else (None, None)
        f_sid, f_mid = fin_sc if isinstance(fin_sc, tuple) and len(fin_sc) == 2 else (None, None)
        if s_mid is not None and f_mid != s_mid:
            return False
        if s_sid is not None and f_sid != s_sid:
            return False
        return True

    def _resolve_event_turn_key(
        ev_obj: dict[str, Any],
        *,
        is_billing: bool,
        extra_nodes: list[dict[str, Any]] | None = None,
        sess_scope: Any = None,
        allow_rid_fb: bool = True,
    ) -> tuple[bool, Any]:
        nonlocal anon_idx_act
        if protocol == "codex":
            for cand_n in [ev_obj, *(extra_nodes or [])]:
                if isinstance(cand_n, dict):
                    f_ct, ok_ct, val_ct = cli_events.find_codex_turn_id_on_event(
                        cand_n, allow_request_id_fallback=allow_rid_fb
                    )
                    if f_ct:
                        if not allow_rid_fb:
                            if not ok_ct:
                                anon_idx_act += 1
                                return True, ("codex_anon", anon_idx_act - 1)
                            return True, ("codex_id", val_ct)
                        _, key_c, anon_idx_act = cli_events.resolve_codex_turn_key(
                            cand_n, anon_idx_act, include_session=False
                        )
                        return True, key_c
            return False, None
        if protocol == "opencode" and is_billing:
            part_d = ev_obj.get("part")
            p_is_dict = isinstance(part_d, dict)
            id_valid, id_str = cli_events.resolve_opencode_step_id(
                part_d if p_is_dict else {}, ev_obj, part_is_dict=p_is_dict
            )
            if id_valid:
                return True, ("oc_id", sess_scope, id_str)
            if (p_is_dict and "id" in part_d) or "id" in ev_obj:
                anon_idx_act += 1
                return True, ("oc_bad_id", anon_idx_act)
        return False, None

    def _has_nonempty(v: Any) -> bool:
        if isinstance(v, str):
            return v != ""
        if isinstance(v, list):
            return len(v) > 0
        if isinstance(v, dict):
            return any(
                _has_nonempty(sv) or (type(sv) in (int, float) and sv > 0)
                for sk, sv in v.items()
                if not str(sk).startswith("_json_dup")
            )
        return False

    def _any_field_nonempty(d: dict[str, Any], keys: tuple[str, ...]) -> bool:
        dups = d.get("_json_dup_keys") if isinstance(d.get("_json_dup_keys"), dict) else {}
        for fk in keys:
            if _has_nonempty(d.get(fk)):
                return True
            if isinstance(dups.get(fk), list) and any(_has_nonempty(av) for av in dups[fk]):
                return True
        return False

    def _inspect_content_blocks(mc: Any) -> tuple[bool, bool, bool]:
        b_vis = False
        b_reas = False
        b_open = False
        if isinstance(mc, list):
            for blk in mc:
                if isinstance(blk, dict):
                    bt = str(blk.get("type") or "").strip().lower()
                    if bt in ("thinking", "redacted_thinking", "reasoning", "summary_text"):
                        b_open = True
                        if _any_field_nonempty(blk, ("thinking", "reasoning", "text", "summary", "data", "signature")):
                            b_reas = True
                    elif bt in ("tool_use", "tool_call", "server_tool_use", "mcp_tool_use", "function_call"):
                        b_vis = True
                        b_open = True
                    elif bt in ("tool_result", "input_text", "input_image", "input_audio"):
                        continue
                    else:
                        if bt in ("text", "output_text"):
                            b_open = True
                        if _any_field_nonempty(blk, ("text", "content", "input", "arguments", "partial_json", "refusal")):
                            b_vis = True
                elif _has_nonempty(blk):
                    b_vis = True
        elif _has_nonempty(mc):
            b_vis = True
        return b_vis, b_reas, b_open

    def _inspect_delta_val(dv: Any, parent_type: str) -> tuple[bool, bool, bool]:
        d_vis = False
        d_reas = False
        d_open = False
        if isinstance(dv, str):
            if dv != "":
                d_open = True
                if "reasoning" in parent_type or "thinking" in parent_type:
                    d_reas = True
                else:
                    d_vis = True
        elif isinstance(dv, dict):
            dt = str(dv.get("type") or "").strip().lower()
            dr = str(dv.get("role") or "").strip().lower()
            if dr == "assistant" or dt.endswith("_delta"):
                d_open = True
            if dt in ("thinking_delta", "reasoning_delta", "signature_delta") or (
                not dt and _any_field_nonempty(dv, ("thinking", "reasoning", "reasoning_content", "reasoning_details", "signature"))
            ):
                if _any_field_nonempty(dv, ("thinking", "reasoning", "reasoning_content", "reasoning_details", "signature", "text", "summary")):
                    d_reas = True
            if dt not in ("thinking_delta", "reasoning_delta", "signature_delta"):
                if dt in ("text_delta", "input_json_delta", "tool_use_delta", "citations_delta") or _any_field_nonempty(
                    dv,
                    (
                        "text",
                        "partial_json",
                        "content",
                        "input",
                        "arguments",
                        "tool_calls",
                        "function_call",
                        "refusal",
                        "audio",
                        "citation",
                    ),
                ):
                    d_vis = True
                if _any_field_nonempty(dv, ("thinking", "reasoning", "reasoning_content", "reasoning_details")):
                    d_reas = True
        return d_vis, d_reas, d_open

    def _inspect_item_obj(it: dict[str, Any]) -> tuple[bool, bool, bool]:
        i_vis = False
        i_reas = False
        i_open = False
        it_type = str(it.get("type") or "").strip().lower()
        if (
            it_type.endswith("_call")
            or it_type.endswith("_call_output")
            or it_type
            in (
                "command_execution",
                "mcp_tool_call",
                "tool_call",
                "tool_use",
                "function_call",
                "custom_tool_call",
                "file_change",
                "web_search",
                "mcp_list_tools",
                "mcp_approval_request",
            )
        ):
            i_vis = True
            i_open = True
        elif it_type in ("agent_message", "assistant_message", "message"):
            it_role = str(it.get("role") or "").strip().lower()
            if it_role not in ("user", "system", "tool", "tool_result", "developer", "human"):
                i_open = True
                bv, br, bo = _inspect_content_blocks(it.get("content"))
                i_vis = i_vis or bv
                i_reas = i_reas or br
                i_open = i_open or bo
                if _any_field_nonempty(it, ("text", "tool_calls", "function_call", "refusal", "audio")):
                    i_vis = True
                if _any_field_nonempty(it, ("summary", "reasoning", "reasoning_content", "reasoning_details", "thinking")):
                    i_reas = True
        elif it_type in ("reasoning", "thinking"):
            i_open = True
            bv, br, _ = _inspect_content_blocks(it.get("content"))
            i_vis = i_vis or bv
            i_reas = i_reas or br
            if _any_field_nonempty(it, ("text", "summary", "reasoning", "reasoning_details", "thinking")):
                i_reas = True
        return i_vis, i_reas, i_open

    def _classify_activity_node(
        node_d: dict[str, Any], *, is_billing_ev: bool, depth: int = 0
    ) -> tuple[bool, bool, bool, list[dict[str, Any]]]:
        n_vis = False
        n_reas = False
        n_open = False
        scope_nodes: list[dict[str, Any]] = [node_d]
        n_type = str(node_d.get("type") or "").strip().lower()
        n_dups = node_d.get("_json_dup_keys") if isinstance(node_d.get("_json_dup_keys"), dict) else {}

        if depth < 16:
            nested_keys: list[str] = ["response", "turn", "part", "result"]
            if not is_billing_ev:
                nested_keys.extend(["event", "msg"])
                if n_type in (
                    "stream_event",
                    "event",
                    "raw_model_event",
                    "model_event",
                    "chunk",
                    "message.part.updated",
                    "part.updated",
                ):
                    nested_keys.append("data")
            for nk in nested_keys:
                sub_cands: list[dict[str, Any]] = []
                if isinstance(node_d.get(nk), dict):
                    sub_cands.append(node_d[nk])
                if isinstance(n_dups.get(nk), list):
                    sub_cands.extend(x for x in n_dups[nk] if isinstance(x, dict))
                for sub_d in sub_cands:
                    if nk in ("response", "part", "result"):
                        out_lists: list[list[Any]] = []
                        if isinstance(sub_d.get("output"), list):
                            out_lists.append(sub_d["output"])
                        s_dups = sub_d.get("_json_dup_keys") if isinstance(sub_d.get("_json_dup_keys"), dict) else {}
                        if isinstance(s_dups.get("output"), list):
                            out_lists.extend(x for x in s_dups["output"] if isinstance(x, list))
                        for o_list in out_lists:
                            for o_it in o_list:
                                if isinstance(o_it, dict):
                                    iv, ir, io = _inspect_item_obj(o_it)
                                    n_vis = n_vis or iv
                                    n_reas = n_reas or ir
                                    n_open = n_open or io
                    sv, sr, so, sub_sc = _classify_activity_node(
                        sub_d, is_billing_ev=is_billing_ev, depth=depth + 1
                    )
                    n_vis = n_vis or sv
                    n_reas = n_reas or sr
                    n_open = n_open or so
                    scope_nodes.extend(sub_sc)

        if n_type in (
            "item.completed",
            "item.updated",
            "item.started",
            "response.output_item.added",
            "response.output_item.done",
        ):
            item_objs: list[dict[str, Any]] = []
            if isinstance(node_d.get("item"), dict):
                item_objs.append(node_d["item"])
            if isinstance(n_dups.get("item"), list):
                item_objs.extend(x for x in n_dups["item"] if isinstance(x, dict))
            for it in item_objs:
                iv, ir, io = _inspect_item_obj(it)
                n_vis = n_vis or iv
                n_reas = n_reas or ir
                n_open = n_open or io
        elif n_type in (
            "tool",
            "tool_use",
            "tool_call",
            "function_call",
            "patch",
            "exec_command_begin",
            "exec_command_end",
            "patch_apply_begin",
            "patch_apply_end",
            "mcp_tool_call_begin",
            "mcp_tool_call_end",
            "web_search_begin",
            "web_search_end",
        ):
            n_vis = True
            n_open = True
        elif n_type in ("content_block_start", "response.content_part.added", "response.content_part.done"):
            n_open = True
            cb_objs: list[dict[str, Any]] = []
            for cb_k in ("content_block", "part"):
                if isinstance(node_d.get(cb_k), dict):
                    cb_objs.append(node_d[cb_k])
                if isinstance(n_dups.get(cb_k), list):
                    cb_objs.extend(x for x in n_dups[cb_k] if isinstance(x, dict))
            if cb_objs:
                bv, br, bo = _inspect_content_blocks(cb_objs)
                n_vis = n_vis or bv
                n_reas = n_reas or br
                n_open = n_open or bo
        elif n_type in ("content_block_delta", "message_delta"):
            n_open = True
            d_vals: list[Any] = []
            if "delta" in node_d:
                d_vals.append(node_d.get("delta"))
            if isinstance(n_dups.get("delta"), list):
                d_vals.extend(n_dups["delta"])
            for dv in d_vals:
                dv_v, dv_r, dv_o = _inspect_delta_val(dv, n_type)
                n_vis = n_vis or dv_v
                n_reas = n_reas or dv_r
                n_open = n_open or dv_o
            if n_type == "message_delta" and isinstance(node_d.get("usage"), dict):
                md_out = node_d["usage"].get("output_tokens")
                if type(md_out) is int and md_out > 0:
                    n_vis = True
        elif n_type in (
            "agent_message_delta",
            "agent_message",
        ):
            n_open = True
            if _any_field_nonempty(node_d, ("delta", "text", "arguments", "input", "refusal", "transcript", "message", "content")):
                n_vis = True
        elif n_type in (
            "agent_reasoning_delta",
            "agent_reasoning",
            "agent_reasoning_raw_content",
            "agent_reasoning_raw_content_delta",
        ):
            n_open = True
            if _any_field_nonempty(node_d, ("delta", "text", "reasoning", "summary", "content")):
                n_reas = True
        elif n_type.startswith("response."):
            n_open = True
            if "reasoning" in n_type or "thinking" in n_type:
                if _any_field_nonempty(node_d, ("delta", "text", "reasoning", "summary", "content")):
                    n_reas = True
            else:
                if "_call." in n_type or _any_field_nonempty(
                    node_d,
                    (
                        "delta",
                        "text",
                        "arguments",
                        "input",
                        "refusal",
                        "transcript",
                        "message",
                        "content",
                        "partial_image_b64",
                        "partial_image",
                        "code",
                        "result",
                        "image_url",
                        "b64_json",
                    ),
                ):
                    n_vis = True
        elif n_type in ("text", "reasoning", "thinking") or isinstance(node_d.get("part"), dict):
            part_objs: list[dict[str, Any]] = []
            if isinstance(node_d.get("part"), dict):
                part_objs.append(node_d["part"])
            if isinstance(n_dups.get("part"), list):
                part_objs.extend(x for x in n_dups["part"] if isinstance(x, dict))
            if not part_objs:
                part_objs.append(node_d)
            for part_d in part_objs:
                p_type = str(part_d.get("type") or n_type).strip().lower()
                if p_type in ("step_start", "step-start", "step.started", "step_finish", "step-finish"):
                    continue
                if p_type in ("tool", "tool_use", "tool_call", "function_call", "patch"):
                    n_vis = True
                    n_open = True
                elif p_type in ("reasoning", "thinking"):
                    if _any_field_nonempty(part_d, ("text", "content", "reasoning", "reasoning_details", "thinking")):
                        n_reas = True
                        n_open = True
                else:
                    if _any_field_nonempty(part_d, ("text", "content", "input", "arguments", "tool", "callID", "call_id")):
                        n_vis = True
                        n_open = True
                    state_d = part_d.get("state")
                    if isinstance(state_d, dict) and _any_field_nonempty(state_d, ("input", "arguments", "raw", "tool")):
                        n_vis = True
                        n_open = True
                    if _any_field_nonempty(part_d, ("reasoning", "reasoning_content", "reasoning_details", "thinking")):
                        n_reas = True
                        n_open = True

        n_role = str(node_d.get("role") or "").strip().lower()
        has_assistant_role = n_role == "assistant" or (
            isinstance(n_dups.get("role"), list)
            and any(str(rv or "").strip().lower() == "assistant" for rv in n_dups["role"])
        )
        has_assistant_type = n_type in ("assistant", "message_start") or (
            isinstance(n_dups.get("type"), list)
            and any(str(tv or "").strip().lower() in ("assistant", "message_start") for tv in n_dups["type"])
        )
        is_non_assistant_top = (
            not has_assistant_role
            and not has_assistant_type
            and (
                n_type in ("user", "system", "tool_result", "human")
                or n_role in ("user", "system", "tool", "tool_result", "developer", "human")
            )
        )
        if not is_non_assistant_top and (
            has_assistant_type
            or n_type == "message"
            or has_assistant_role
            or isinstance(node_d.get("message"), dict)
        ):
            if has_assistant_type or has_assistant_role:
                n_open = True
            msg_objs: list[dict[str, Any]] = []
            if isinstance(node_d.get("message"), dict):
                msg_objs.append(node_d["message"])
            if isinstance(n_dups.get("message"), list):
                msg_objs.extend(x for x in n_dups["message"] if isinstance(x, dict))
            if not msg_objs or has_assistant_role or has_assistant_type or n_type == "message":
                msg_objs.append(node_d)
            for msg_d in msg_objs:
                m_dups = msg_d.get("_json_dup_keys") if isinstance(msg_d.get("_json_dup_keys"), dict) else {}
                m_role = str(msg_d.get("role") or "").strip().lower()
                m_has_asst = m_role == "assistant" or (
                    isinstance(m_dups.get("role"), list)
                    and any(str(rv or "").strip().lower() == "assistant" for rv in m_dups["role"])
                )
                if not m_has_asst and not has_assistant_role and not has_assistant_type and m_role in (
                    "user",
                    "system",
                    "tool",
                    "tool_result",
                    "developer",
                    "human",
                ):
                    continue
                if m_has_asst:
                    n_open = True
                bv, br, bo = _inspect_content_blocks(msg_d.get("content"))
                n_vis = n_vis or bv
                n_reas = n_reas or br
                n_open = n_open or bo
                if _any_field_nonempty(msg_d, ("tool_calls", "function_call", "refusal", "audio")):
                    n_vis = True
                    n_open = True
                if _any_field_nonempty(msg_d, ("reasoning", "reasoning_content", "reasoning_details", "thinking")):
                    n_reas = True
                    n_open = True

        if "delta" in node_d or "delta" in n_dups:
            d_cands: list[Any] = []
            if "delta" in node_d:
                d_cands.append(node_d.get("delta"))
            if isinstance(n_dups.get("delta"), list):
                d_cands.extend(n_dups["delta"])
            for d_cand in d_cands:
                dv_v, dv_r, dv_o = _inspect_delta_val(d_cand, n_type)
                n_vis = n_vis or dv_v
                n_reas = n_reas or dv_r
                n_open = n_open or dv_o
        choice_lists: list[list[Any]] = []
        if isinstance(node_d.get("choices"), list):
            choice_lists.append(node_d["choices"])
        if isinstance(n_dups.get("choices"), list):
            choice_lists.extend(x for x in n_dups["choices"] if isinstance(x, list))
        for ch_list in choice_lists:
            for ch in ch_list:
                if not isinstance(ch, dict):
                    continue
                if _has_nonempty(ch.get("text")):
                    n_vis = True
                    n_open = True
                if "delta" in ch:
                    dv_v, dv_r, dv_o = _inspect_delta_val(ch.get("delta"), n_type)
                    n_vis = n_vis or dv_v
                    n_reas = n_reas or dv_r
                    n_open = n_open or dv_o
                if isinstance(ch.get("message"), dict):
                    ch_m = ch["message"]
                    ch_r = str(ch_m.get("role") or "").strip().lower()
                    if ch_r not in ("user", "system", "tool", "tool_result", "developer", "human"):
                        bv, br, bo = _inspect_content_blocks(ch_m.get("content"))
                        n_vis = n_vis or bv
                        n_reas = n_reas or br
                        n_open = n_open or bo or (ch_r == "assistant")
                        if _any_field_nonempty(ch_m, ("tool_calls", "function_call", "refusal", "audio")):
                            n_vis = True
                            n_open = True
                        if _any_field_nonempty(ch_m, ("reasoning", "reasoning_content", "reasoning_details", "thinking")):
                            n_reas = True
                            n_open = True

        return n_vis, n_reas, n_open, scope_nodes

    try:
        parsed_all = cli_events.loads_billing_json(raw_out)
        records = parsed_all if isinstance(parsed_all, list) else [parsed_all]
    except ValueError:
        records = []
        for line in cli_events.split_jsonl_lines(raw_out):
            if line.strip().startswith("{"):
                try:
                    records.append(cli_events.loads_billing_json(line))
                except ValueError:
                    pass

    ambient_act_sess: Any = None
    cdx_act_anon_epoch: dict[Any, int] = {}
    cdx_act_anon_done: dict[Any, bool] = {}

    def _lock_pending_outside_session(new_sess: Any) -> None:
        nonlocal anon_idx_act, unassigned_epoch, current_open_key
        locked_any = False
        for _pk_l, st_l in pending_by_key.items():
            if len(st_l) <= 3:
                continue
            cur_sc_l = st_l[3]
            if isinstance(cur_sc_l, tuple) and cur_sc_l and cur_sc_l[0] == "bad":
                continue
            amb_open_l = st_l[4] if len(st_l) > 4 else None
            if protocol == "opencode":
                s_sid_l = cur_sc_l[0] if (isinstance(cur_sc_l, tuple) and len(cur_sc_l) == 2) else None
                eff_open_sid = s_sid_l if s_sid_l is not None else amb_open_l
                if new_sess is None or eff_open_sid != new_sess:
                    anon_idx_act += 1
                    st_l[3] = ("bad", anon_idx_act)
                    locked_any = True
            else:
                eff_open_sid = cur_sc_l if cur_sc_l is not None else amb_open_l
                if new_sess is None or eff_open_sid != new_sess:
                    anon_idx_act += 1
                    st_l[3] = ("bad", anon_idx_act)
                    locked_any = True
        if locked_any:
            unassigned_epoch += 1
            current_open_key = ("unassigned", unassigned_epoch)

    for raw_ev in records:
        if not isinstance(raw_ev, dict):
            continue
        ev = raw_ev
        kind = cli_events.resolve_protocol_event_kind(protocol, ev)
        if (
            protocol == "agy"
            and kind in ("result", "complete", "done", "error", "turn.failed")
            and isinstance(ev.get("result"), dict)
        ):
            was_agy_err = kind in ("error", "turn.failed")
            ev = cli_events.flatten_agy_result_envelope(ev, ev["result"])
            kind = "error" if was_agy_err else "result"
        if kind in cli_events._IGNORABLE_EVENT_TYPES or kind == cli_events._INTERNAL_BILLING_NOTICE_KIND:
            continue
        prev_ambient_act_sess = ambient_act_sess
        raw_p_act = raw_ev.get("part") if isinstance(raw_ev.get("part"), dict) else None
        act_s_ok, act_s_val = cli_events.resolve_event_session_scope(raw_ev, part=raw_p_act)
        if not act_s_ok:
            anon_idx_act += 1
            ambient_act_sess = ("bad", anon_idx_act)
        elif act_s_val is not None:
            ambient_act_sess = act_s_val
        ev_dups = ev.get("_json_dup_keys") if isinstance(ev.get("_json_dup_keys"), dict) else {}

        is_typeless_step_billing = (
            protocol not in ("codex", "opencode")
            and kind is None
            and not any(x in ev for x in ("role", "tool_call_id"))
            and cli_events.event_carries_billing_fields(ev)
        )
        is_step_billing = (
            (protocol == "codex" and kind == "turn.completed")
            or (protocol == "opencode" and kind == "step_finish")
            or (
                protocol not in ("codex", "opencode")
                and (kind in ("result", "complete", "done") or is_typeless_step_billing)
            )
        )
        is_failed_step_billing = kind in ("turn.failed", "error") and cli_events.event_carries_billing_fields(ev)
        is_billing_ev = is_step_billing or is_failed_step_billing

        ev_visible, ev_reasoning, ev_stream_open, scope_nodes = _classify_activity_node(
            ev, is_billing_ev=is_billing_ev
        )
        if kind in ("result", "complete", "done") or is_typeless_step_billing:
            if _any_field_nonempty(ev, ("result", "output", "text", "content", "response", "tool_calls", "function_call")):
                ev_visible = True
            if _any_field_nonempty(ev, ("reasoning", "reasoning_content", "reasoning_details", "thinking")):
                ev_reasoning = True

        oc_part_type = (
            str(ev["part"].get("type") or "").strip().lower()
            if (protocol == "opencode" and isinstance(ev.get("part"), dict))
            else ""
        )
        is_turn_start = (protocol == "codex" and kind == "turn.started") or (
            protocol == "opencode"
            and (
                kind in ("step_start", "step-start", "step.started")
                or oc_part_type in ("step_start", "step-start", "step.started")
            )
        )
        is_sess_header_act = kind in ("thread.started", "session.started", "session.created", "system")
        if not act_s_ok:
            if is_sess_header_act or is_turn_start or prev_ambient_act_sess is not None:
                _lock_pending_outside_session(None)
        elif act_s_val is not None:
            if (
                is_sess_header_act
                or (prev_ambient_act_sess is not None and act_s_val != prev_ambient_act_sess)
                or (prev_ambient_act_sess is None and is_turn_start)
            ):
                _lock_pending_outside_session(act_s_val)

        if ev_visible or ev_reasoning:
            any_output = True

        if not is_billing_ev:
            if protocol == "opencode":
                oc_sc = _resolve_opencode_scope(ev)
                if is_turn_start:
                    unassigned_epoch += 1
                    current_open_key = ("oc_step", unassigned_epoch)
                    pending_by_key[current_open_key] = [False, False, True, oc_sc, ambient_act_sess]
                if ev_visible or ev_reasoning or ev_stream_open:
                    if (
                        isinstance(current_open_key, tuple)
                        and len(current_open_key) == 2
                        and current_open_key[0] == "oc_step"
                        and current_open_key in pending_by_key
                    ):
                        can_m, merged_sc = _oc_merge_step_scope(pending_by_key[current_open_key][3], oc_sc)
                        if can_m:
                            pending_by_key[current_open_key][3] = merged_sc
                            target_k = current_open_key
                        else:
                            unassigned_epoch += 1
                            target_k = ("oc_step", unassigned_epoch)
                            current_open_key = target_k
                            pending_by_key[target_k] = [False, False, False, oc_sc, ambient_act_sess]
                    else:
                        unassigned_epoch += 1
                        target_k = ("oc_step", unassigned_epoch)
                        current_open_key = target_k
                        pending_by_key[target_k] = [False, False, False, oc_sc, ambient_act_sess]
                    st_oc = pending_by_key[target_k]
                    if ev_visible:
                        st_oc[0] = True
                    if ev_reasoning:
                        st_oc[1] = True
                    if ev_stream_open:
                        st_oc[2] = True
            elif protocol == "codex":
                _, cdx_tid_ok, cdx_tid = _extract_unique_scope_str(scope_nodes, ("thread_id", "session_id", "sessionID"))
                cdx_sess: Any = ("bad", anon_idx_act := anon_idx_act + 1) if not cdx_tid_ok else cdx_tid
                act_ep_sess: Any = cdx_sess if cdx_sess is not None else ambient_act_sess
                if (is_turn_start or ev_visible or ev_reasoning or ev_stream_open) and cdx_act_anon_done.get(
                    act_ep_sess, False
                ):
                    cdx_act_anon_epoch[act_ep_sess] = cdx_act_anon_epoch.get(act_ep_sess, 0) + 1
                    cdx_act_anon_done[act_ep_sess] = False
                if is_turn_start:
                    has_exp_k, exp_k = _resolve_event_turn_key(ev, is_billing=False, extra_nodes=scope_nodes)
                    if has_exp_k:
                        current_open_key = exp_k
                    else:
                        unassigned_epoch += 1
                        current_open_key = ("unassigned", unassigned_epoch)
                    st_ts = pending_by_key.setdefault(
                        current_open_key, [False, False, False, cdx_sess, ambient_act_sess]
                    )
                    st_ts[2] = True
                    if st_ts[3] is None and cdx_sess is not None:
                        st_ts[3] = cdx_sess
                    elif st_ts[3] is not None and cdx_sess is not None and st_ts[3] != cdx_sess:
                        st_ts[3] = ("bad", anon_idx_act := anon_idx_act + 1)
                if ev_visible or ev_reasoning or ev_stream_open:
                    has_act_k, act_k = _resolve_event_turn_key(
                        ev,
                        is_billing=False,
                        extra_nodes=scope_nodes,
                        allow_rid_fb=bool(is_turn_start),
                    )
                    carry_open_ts = False
                    if has_act_k:
                        if (
                            isinstance(current_open_key, tuple)
                            and len(current_open_key) >= 1
                            and current_open_key[0] == "unassigned"
                            and current_open_key in pending_by_key
                        ):
                            prev_un = pending_by_key[current_open_key]
                            if (
                                not prev_un[0]
                                and not prev_un[1]
                                and not (isinstance(prev_un[3], tuple) and prev_un[3] and prev_un[3][0] == "bad")
                                and (prev_un[3] is None or cdx_sess is None or prev_un[3] == cdx_sess)
                            ):
                                pending_by_key.pop(current_open_key, None)
                                carry_open_ts = bool(prev_un[2])
                        target_k = act_k
                        current_open_key = act_k
                    else:
                        if (
                            isinstance(current_open_key, tuple)
                            and len(current_open_key) >= 1
                            and current_open_key[0] == "unassigned"
                            and current_open_key in pending_by_key
                            and pending_by_key[current_open_key][3] is not None
                            and cdx_sess is not None
                            and pending_by_key[current_open_key][3] != cdx_sess
                        ):
                            unassigned_epoch += 1
                            current_open_key = ("unassigned", unassigned_epoch)
                        target_k = current_open_key
                    st_act = pending_by_key.setdefault(
                        target_k, [False, False, carry_open_ts, cdx_sess, ambient_act_sess]
                    )
                    if carry_open_ts:
                        st_act[2] = True
                    if st_act[3] is None and cdx_sess is not None:
                        st_act[3] = cdx_sess
                    elif st_act[3] is not None and cdx_sess is not None and st_act[3] != cdx_sess:
                        st_act[3] = ("bad", anon_idx_act := anon_idx_act + 1)
                    if ev_visible:
                        st_act[0] = True
                    if ev_reasoning:
                        st_act[1] = True
                    if ev_stream_open:
                        st_act[2] = True
            else:
                if ev_visible or ev_reasoning or ev_stream_open:
                    _, oth_sid_ok, oth_sid = _extract_unique_scope_str(
                        scope_nodes, ("session_id", "sessionID", "thread_id")
                    )
                    oth_sess: Any = ("bad", anon_idx_act := anon_idx_act + 1) if not oth_sid_ok else oth_sid
                    target_k = ("other_scope", unassigned_epoch, oth_sess)
                    st_oth = pending_by_key.setdefault(
                        target_k, [False, False, False, oth_sess, ambient_act_sess]
                    )
                    if ev_visible:
                        st_oth[0] = True
                    if ev_reasoning:
                        st_oth[1] = True
                    if ev_stream_open:
                        st_oth[2] = True
        else:
            resolved_keys: list[Any] = []
            if protocol == "codex":
                has_bill_k, bill_k = _resolve_event_turn_key(ev, is_billing=True, extra_nodes=scope_nodes)
                fin_tid_ok, fin_tid = cli_events.resolve_event_session_scope(ev)
                fin_sess_tag_c: Any = (
                    ("bad", anon_idx_act := anon_idx_act + 1)
                    if not fin_tid_ok
                    else (fin_tid if fin_tid is not None else ambient_act_sess)
                )

                def _cdx_sess_ok(st_entry: list[Any]) -> bool:
                    if not fin_tid_ok:
                        return False
                    st_s = st_entry[3] if len(st_entry) > 3 else None
                    if isinstance(st_s, tuple) and st_s and st_s[0] == "bad":
                        return False
                    if st_s is not None and fin_tid != st_s:
                        return False
                    return True

                if has_bill_k:
                    if cdx_act_anon_done.get(fin_sess_tag_c, False):
                        cdx_act_anon_epoch[fin_sess_tag_c] = cdx_act_anon_epoch.get(fin_sess_tag_c, 0) + 1
                        cdx_act_anon_done[fin_sess_tag_c] = False
                    scoped_bill_k = ("codex_seen", fin_sess_tag_c, bill_k)
                    if scoped_bill_k not in seen_completed_keys:
                        if bill_k in pending_by_key:
                            if _cdx_sess_ok(pending_by_key[bill_k]):
                                resolved_keys.append(bill_k)
                        elif (
                            isinstance(current_open_key, tuple)
                            and len(current_open_key) >= 1
                            and current_open_key[0] == "unassigned"
                            and current_open_key in pending_by_key
                            and _cdx_sess_ok(pending_by_key[current_open_key])
                        ):
                            resolved_keys.append(current_open_key)
                    seen_completed_keys.add(scoped_bill_k)
                else:
                    cur_act_ep = cdx_act_anon_epoch.get(fin_sess_tag_c, 0)
                    anon_slot = ("codex_default", fin_sess_tag_c, cur_act_ep)
                    cdx_act_anon_done[fin_sess_tag_c] = True
                    if anon_slot not in seen_completed_keys:
                        matching_open_cdx = [pk for pk, st_e in pending_by_key.items() if _cdx_sess_ok(st_e)]
                        if (
                            current_open_key in pending_by_key
                            and _cdx_sess_ok(pending_by_key[current_open_key])
                            and (
                                (
                                    isinstance(current_open_key, tuple)
                                    and len(current_open_key) >= 1
                                    and current_open_key[0] == "unassigned"
                                )
                                or len(matching_open_cdx) == 1
                            )
                        ):
                            resolved_keys.append(current_open_key)
                        elif len(matching_open_cdx) == 1:
                            resolved_keys.append(matching_open_cdx[0])
                    seen_completed_keys.add(anon_slot)
            elif protocol == "opencode":
                fin_oc_sc = _resolve_opencode_scope(ev)
                fin_oc_sid = (
                    (fin_oc_sc[0] if fin_oc_sc[0] is not None else ambient_act_sess)
                    if (isinstance(fin_oc_sc, tuple) and len(fin_oc_sc) == 2 and fin_oc_sc[0] != "bad")
                    else fin_oc_sc
                )
                has_bill_k, bill_k = _resolve_event_turn_key(ev, is_billing=True, sess_scope=fin_oc_sid)
                can_resolve_oc = (not has_bill_k) or (bill_k not in seen_completed_keys)
                if has_bill_k:
                    seen_completed_keys.add(bill_k)
                if can_resolve_oc:
                    if (
                        isinstance(current_open_key, tuple)
                        and len(current_open_key) == 2
                        and current_open_key[0] == "oc_step"
                        and current_open_key in pending_by_key
                        and _oc_finish_matches_step(pending_by_key[current_open_key][3], fin_oc_sc)
                    ):
                        resolved_keys.append(current_open_key)
                    else:
                        f_mid = fin_oc_sc[1] if isinstance(fin_oc_sc, tuple) and len(fin_oc_sc) == 2 and fin_oc_sc[0] != "bad" else None
                        oc_cands = [
                            pk
                            for pk in reversed(list(pending_by_key.keys()))
                            if isinstance(pk, tuple)
                            and len(pk) == 2
                            and pk[0] == "oc_step"
                            and _oc_finish_matches_step(pending_by_key[pk][3], fin_oc_sc)
                        ]
                        if oc_cands:
                            exact_mid = [
                                pk
                                for pk in oc_cands
                                if f_mid is not None
                                and isinstance(pending_by_key[pk][3], tuple)
                                and len(pending_by_key[pk][3]) == 2
                                and pending_by_key[pk][3][1] == f_mid
                            ]
                            resolved_keys.append(exact_mid[0] if exact_mid else oc_cands[0])
            else:
                _, fin_oth_ok, fin_oth_sid = _extract_unique_scope_str(
                    [ev], ("session_id", "sessionID", "thread_id")
                )
                eff_fin_oth_sid: Any = (
                    ("bad", anon_idx_act := anon_idx_act + 1)
                    if not fin_oth_ok
                    else (fin_oth_sid if fin_oth_sid is not None else ambient_act_sess)
                )
                anon_slot = ("other_total", eff_fin_oth_sid)
                if anon_slot not in seen_completed_keys and fin_oth_ok:
                    for pk, st_v in list(pending_by_key.items()):
                        if not (isinstance(pk, tuple) and len(pk) >= 1 and pk[0] == "other_scope"):
                            continue
                        pk_s = st_v[3] if len(st_v) > 3 else None
                        if isinstance(pk_s, tuple) and pk_s and pk_s[0] == "bad":
                            continue
                        if pk_s is not None and fin_oth_sid != pk_s:
                            continue
                        resolved_keys.append(pk)
                seen_completed_keys.add(anon_slot)

            step_vis = bool(ev_visible)
            step_reas = bool(ev_reasoning)
            for rk in resolved_keys:
                p_flags = pending_by_key.pop(rk, None)
                if p_flags is not None:
                    step_vis = step_vis or bool(p_flags[0])
                    step_reas = step_reas or bool(p_flags[1])
            unassigned_epoch += 1
            current_open_key = ("unassigned", unassigned_epoch)

            if is_step_billing and (step_vis or step_reas):
                u_ds: list[dict[str, Any]] = []
                if isinstance(ev.get("usage"), dict):
                    u_ds.append(ev["usage"])
                if isinstance(ev_dups.get("usage"), list):
                    u_ds.extend(x for x in ev_dups["usage"] if isinstance(x, dict))
                if not u_ds and protocol == "opencode":
                    part_for_u = ev.get("part") if isinstance(ev.get("part"), dict) else {}
                    norm_u, alt_us, _, _ = cli_events.normalize_opencode_usage_candidates(part_for_u, ev)
                    if isinstance(norm_u, dict):
                        u_ds.append(norm_u)
                    for au in alt_us:
                        if isinstance(au, dict) and au is not norm_u:
                            u_ds.append(au)
                for u_d in u_ds:
                    has_o, o_ok, o_val, _ = _reconcile_mapping_nonneg_ints(
                        u_d, ("output_tokens", "completion_tokens")
                    )
                    r_val = u_d.get("reasoning_tokens")
                    r_pos = type(r_val) is int and r_val > 0
                    tot_v = u_d.get("total_tokens")
                    tot_ok_s = type(tot_v) is int and tot_v >= 0
                    in_h, in_ok_s, in_v, _ = _reconcile_mapping_nonneg_ints(u_d, ("input_tokens", "prompt_tokens"))
                    has_pos_or_bad_add_s = any(
                        k in u_d and (type(u_d.get(k)) is not int or u_d.get(k) != 0)
                        for k in ("cache_read_input_tokens", "cache_creation_input_tokens")
                    )
                    if not has_pos_or_bad_add_s and not has_o and in_h and in_ok_s and tot_ok_s and tot_v >= in_v:
                        has_o = True
                        o_ok = True
                        o_val = tot_v - in_v
                    add_r = u_d.get("cache_read_input_tokens")
                    add_c = u_d.get("cache_creation_input_tokens")
                    add_cache_v = (int(add_r) if type(add_r) is int and add_r > 0 else 0) + (
                        int(add_c) if type(add_c) is int and add_c > 0 else 0
                    )
                    tot_exceeds_in = (
                        type(tot_v) is int
                        and in_h
                        and tot_v > in_v + add_cache_v + (int(r_val) if (protocol == "opencode" and r_pos) else 0)
                    )
                    if step_vis and has_o and o_ok and o_val == 0:
                        per_step_contradiction = True
                    elif step_reas and has_o and o_ok and o_val == 0 and not r_pos and not tot_exceeds_in:
                        per_step_contradiction = True
    has_unfinished_trailing_turn = len(pending_by_key) > 0
    return any_output, per_step_contradiction, has_unfinished_trailing_turn


def _extract_raw_billing_events_seq(protocol: str, raw_out: str) -> list[tuple[Any, dict[str, Any]]]:
    """Return all raw designated billing events in chronological ``(key, normalized_event)`` order."""
    try:
        parsed = cli_events.loads_billing_json(raw_out)
        records = parsed if isinstance(parsed, list) else [parsed]
    except ValueError:
        records = []
        for line in cli_events.split_jsonl_lines(raw_out):
            if line.strip().startswith("{"):
                try:
                    records.append(cli_events.loads_billing_json(line))
                except ValueError:
                    pass
    seq: list[tuple[Any, dict[str, Any]]] = []
    anon_idx = 0
    explicit_seq_sessions: set[str] = set()
    billing_seq_scopes: set[Any] = set()
    raw_explicit_seq_scopes: set[Any] = set()
    ambient_seq_sess: Any = None
    cdx_seq_anon_epoch: dict[Any, int] = {}
    cdx_seq_anon_done: dict[Any, bool] = {}
    cdx_seq_open_tids: dict[Any, dict[Any, None]] = {}
    cdx_seq_done_tids: dict[Any, set[str]] = {}
    cdx_seq_anon_bound_tids: set[tuple[Any, str]] = set()
    cdx_seq_explicit_done_tids: set[tuple[Any, str]] = set()
    cdx_seq_last_anon_bound: dict[Any, str | None] = {}
    cdx_seq_seen_unbound_anon: set[Any] = set()
    cdx_seq_seen_explicit: set[Any] = set()
    cdx_seq_req_tracker = cli_events.CodexTurnRequestTracker()
    for event in records:
        if not isinstance(event, dict):
            continue
        kind = cli_events.resolve_protocol_event_kind(protocol, event)
        if (
            protocol == "agy"
            and (kind in ("result", "complete", "done") or cli_events.is_failure_event_kind(kind))
            and isinstance(event.get("result"), dict)
        ):
            res_d = event["result"]
            was_agy_err_b = (
                cli_events.is_failure_event_kind(kind)
                or cli_events.inspect_error_and_status_flags(event, agy_strict_status=True)[0]
                or cli_events.inspect_error_and_status_flags(res_d, agy_strict_status=True, check_nested_type=True)[0]
            )
            event = cli_events.flatten_agy_result_envelope(event, res_d)
            kind = "error" if was_agy_err_b else "result"
        if kind in ("debug", "log", "progress", "tool", "tool_result", cli_events._INTERNAL_BILLING_NOTICE_KIND):
            continue
        raw_part_b = event.get("part") if isinstance(event.get("part"), dict) else None
        ev_s_ok_b, ev_s_val_b = cli_events.resolve_event_session_scope(event, part=raw_part_b)
        if not ev_s_ok_b:
            anon_idx += 1
            ambient_seq_sess = ("bad_ambient", anon_idx)
        elif ev_s_val_b is not None:
            explicit_seq_sessions.add(ev_s_val_b)
            ambient_seq_sess = ev_s_val_b
        ev_b_type_dups = (
            event["_json_dup_keys"]["type"]
            if (isinstance(event.get("_json_dup_keys"), dict) and isinstance(event["_json_dup_keys"].get("type"), list))
            else ()
        )
        allow_recov_b = not cli_events.is_terminal_or_failure_cli_event(protocol, kind, event)
        ev_b_err, _ = cli_events.inspect_error_and_status_flags(
            event, allow_recoverable_tool_items=allow_recov_b
        )
        failed_b = (
            cli_events.is_failure_event_kind(kind)
            or any(cli_events.is_failure_event_kind(t) for t in ev_b_type_dups)
            or ev_b_err
        )
        if protocol == "codex":
            cdx_b_item_err = (
                cli_events.inspect_error_and_status_flags(
                    event["item"], check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                )[0]
                if isinstance(event.get("item"), dict)
                else False
            )
            cdx_bs_ok, cdx_bs_val = cli_events.resolve_event_session_scope(event)
            eff_cdx_bs_ok = cdx_bs_ok and not (
                cdx_bs_val is None
                and isinstance(ambient_seq_sess, tuple)
                and ambient_seq_sess
                and ambient_seq_sess[0] == "bad_ambient"
            )
            cur_seq_ep_sess: Any = (
                ("bad_ep", anon_idx)
                if not eff_cdx_bs_ok
                else (cdx_bs_val if cdx_bs_val is not None else ambient_seq_sess)
            )
            is_failed_codex_b = (failed_b or cdx_b_item_err) and cli_events.event_carries_billing_fields(event)
            open_seq_tids = cdx_seq_open_tids.setdefault(cur_seq_ep_sess, {})
            if kind != "turn.completed" and not is_failed_codex_b:
                if kind not in ("thread.started", "session.started", "session.created", "system"):
                    cdx_seq_last_anon_bound[cur_seq_ep_sess] = None
                    if cdx_seq_anon_done.get(cur_seq_ep_sess, False):
                        cdx_seq_anon_epoch[cur_seq_ep_sess] = cdx_seq_anon_epoch.get(cur_seq_ep_sess, 0) + 1
                        cdx_seq_anon_done[cur_seq_ep_sess] = False
                    f_st, ok_st, tid_st = cli_events.find_codex_turn_id_on_event(
                        event, allow_request_id_fallback=(kind == "turn.started")
                    )
                    if f_st:
                        if ok_st:
                            if len(open_seq_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_seq_tids:
                                open_seq_tids.clear()
                            if (
                                tid_st not in cdx_seq_done_tids.get(cur_seq_ep_sess, set())
                                and tid_st not in open_seq_tids
                            ):
                                open_seq_tids[tid_st] = None
                        else:
                            open_seq_tids.setdefault(cli_events._CDX_SENTINEL_BAD_TID, None)
                    elif kind == "turn.started":
                        if not open_seq_tids:
                            open_seq_tids[cli_events._CDX_SENTINEL_UNTAGGED_TS] = None
                        else:
                            open_seq_tids.setdefault(cli_events._CDX_SENTINEL_COMPETING_UNTAGGED, None)
                continue
            cur_seq_ep = cdx_seq_anon_epoch.get(cur_seq_ep_sess, 0)
            codex_id_ok, key, anon_idx = cli_events.resolve_codex_turn_key(
                event,
                anon_idx,
                ambient_session=ambient_seq_sess,
                default_epoch=cur_seq_ep,
            )
            mixed_seq_tid = False
            is_anon_seq_turn = isinstance(key, tuple) and len(key) >= 1 and key[0] == "codex_default"
            if isinstance(key, tuple) and len(key) == 3 and key[0] == "codex_id":
                tid_sfin = str(key[2])
                _srids_ok, _srids_fin, _is_mixed_stid = cdx_seq_req_tracker.observe_terminal(
                    cur_seq_ep_sess, tid_sfin, event
                )
                if _is_mixed_stid:
                    mixed_seq_tid = True
                cdx_seq_last_anon_bound[cur_seq_ep_sess] = None
                if cdx_seq_anon_done.get(cur_seq_ep_sess, False):
                    cdx_seq_anon_epoch[cur_seq_ep_sess] = cdx_seq_anon_epoch.get(cur_seq_ep_sess, 0) + 1
                    cdx_seq_anon_done[cur_seq_ep_sess] = False
                if len(open_seq_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_seq_tids:
                    open_seq_tids.clear()
                open_seq_tids.pop(tid_sfin, None)
                cdx_seq_done_tids.setdefault(cur_seq_ep_sess, set()).add(tid_sfin)
                cdx_seq_explicit_done_tids.add((cur_seq_ep_sess, tid_sfin))
                cdx_seq_seen_explicit.add(cur_seq_ep_sess)
                if (cur_seq_ep_sess, tid_sfin) in cdx_seq_anon_bound_tids:
                    mixed_seq_tid = True
            elif is_anon_seq_turn:
                last_sbound = cdx_seq_last_anon_bound.get(cur_seq_ep_sess)
                if last_sbound is not None:
                    key = ("codex_id", key[1], last_sbound)
                    is_anon_seq_turn = False
                    if (cur_seq_ep_sess, last_sbound) in cdx_seq_explicit_done_tids:
                        mixed_seq_tid = True
                elif len(open_seq_tids) == 1 and isinstance(next(iter(open_seq_tids)), str):
                    bound_stid = next(iter(open_seq_tids))
                    del open_seq_tids[bound_stid]
                    key = ("codex_id", key[1], bound_stid)
                    is_anon_seq_turn = False
                    cdx_seq_done_tids.setdefault(cur_seq_ep_sess, set()).add(bound_stid)
                    cdx_seq_anon_bound_tids.add((cur_seq_ep_sess, bound_stid))
                    cdx_seq_last_anon_bound[cur_seq_ep_sess] = bound_stid
                    cdx_seq_seen_explicit.add(cur_seq_ep_sess)
                    if (cur_seq_ep_sess, bound_stid) in cdx_seq_explicit_done_tids:
                        mixed_seq_tid = True
                else:
                    if open_seq_tids and not (
                        len(open_seq_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_seq_tids
                    ):
                        mixed_seq_tid = True
                    if len(open_seq_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_seq_tids:
                        open_seq_tids.clear()
                    cdx_seq_anon_done[cur_seq_ep_sess] = True
                    cdx_seq_seen_unbound_anon.add(cur_seq_ep_sess)
            else:
                cdx_seq_last_anon_bound[cur_seq_ep_sess] = None
                if cdx_seq_anon_done.get(cur_seq_ep_sess, False):
                    cdx_seq_anon_epoch[cur_seq_ep_sess] = cdx_seq_anon_epoch.get(cur_seq_ep_sess, 0) + 1
                    cdx_seq_anon_done[cur_seq_ep_sess] = False
                mixed_seq_tid = True
            raw_explicit_seq_scopes.add(("bad", key) if not cdx_bs_ok else cdx_bs_val)
            sess_tag_cb: Any = (
                ("bad", key)
                if not eff_cdx_bs_ok
                else (cdx_bs_val if cdx_bs_val is not None else ambient_seq_sess)
            )
            billing_seq_scopes.add(sess_tag_cb)
            event = {**event, "_session_scope": sess_tag_cb}
            if (
                not codex_id_ok
                or not eff_cdx_bs_ok
                or is_failed_codex_b
                or mixed_seq_tid
                or (is_anon_seq_turn and cur_seq_ep > 0)
            ):
                event = {**event, "_incomplete_step": True}
        elif protocol == "opencode":
            raw_event = event
            item = raw_event.get("part")
            part_is_dict = isinstance(item, dict)
            oc_b_part_err = (
                cli_events.inspect_error_and_status_flags(
                    item, check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                )[0]
                if part_is_dict
                else False
            )
            is_failed_oc_b = (failed_b or oc_b_part_err) and cli_events.event_carries_billing_fields(raw_event)
            if kind != "step_finish" and not is_failed_oc_b:
                continue
            if not part_is_dict:
                item = {}
            norm_usage, alt_oc_usages, cache_ok, oc_usage_conflict = cli_events.normalize_opencode_usage_candidates(
                item, raw_event
            )
            has_raw_sc, raw_sc_val, raw_sc_conflict = cli_events.reconcile_opencode_step_cost(item, raw_event)
            has_raw_tc, raw_tc_val, raw_tc_conflict = cli_events.reconcile_opencode_total_cost(item, raw_event)
            oc_bs_ok, oc_bs_val = cli_events.resolve_event_session_scope(
                raw_event, part=(item if part_is_dict else None)
            )
            if "part" in raw_event and not part_is_dict and raw_event.get("part") is not None:
                oc_bs_ok = False
            eff_oc_bs_ok = oc_bs_ok and not (
                oc_bs_val is None
                and isinstance(ambient_seq_sess, tuple)
                and ambient_seq_sess
                and ambient_seq_sess[0] == "bad_ambient"
            )
            eff_oc_bs_sess: Any = oc_bs_val if oc_bs_val is not None else ambient_seq_sess
            id_valid, id_str = cli_events.resolve_opencode_step_id(item, raw_event, part_is_dict=part_is_dict)
            is_anon_step = (not id_valid) or (not eff_oc_bs_ok)
            if is_anon_step:
                key: Any = ("anon", anon_idx)
                anon_idx += 1
            else:
                key = ("id", eff_oc_bs_sess, id_str)
            raw_explicit_seq_scopes.add(("bad", key) if not oc_bs_ok else oc_bs_val)
            sess_tag_ob: Any = ("bad", key) if not eff_oc_bs_ok else eff_oc_bs_sess
            billing_seq_scopes.add(sess_tag_ob)
            if norm_usage is None:
                norm_inc: dict[str, Any] = {"_incomplete_step": True, "_session_scope": sess_tag_ob}
                if (
                    oc_usage_conflict
                    or bool(raw_event.get("_json_dup_conflict"))
                    or (part_is_dict and bool(item.get("_json_dup_conflict")))
                ):
                    norm_inc["_json_dup_conflict"] = True
                if has_raw_sc:
                    norm_inc["step_cost_usd"] = raw_sc_val
                if has_raw_tc:
                    norm_inc["total_cost_usd"] = raw_tc_val
                if raw_sc_conflict or raw_tc_conflict:
                    norm_inc["_step_cost_conflict"] = True
                seq.append((key, norm_inc))
                continue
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
                norm_usage = {**norm_usage, "_json_dup_conflict": True}
            event = {"usage": norm_usage, "_session_scope": sess_tag_ob}
            if alt_oc_usages:
                event["_json_dup_keys"] = {"usage": alt_oc_usages}
            if is_anon_step or not cache_ok or has_oc_dup or is_failed_oc_b:
                event["_incomplete_step"] = True
            if has_oc_dup:
                event["_json_dup_conflict"] = True
            if has_raw_sc:
                event["step_cost_usd"] = raw_sc_val
            if has_raw_tc:
                event["total_cost_usd"] = raw_tc_val
            if raw_sc_conflict or raw_tc_conflict:
                event["_step_cost_conflict"] = True
        else:
            other_b_nested_err = False
            if event.get("role") == "assistant" or kind == "assistant":
                msg_b = event.get("message", event)
                if isinstance(msg_b, dict):
                    if msg_b is not event and cli_events.inspect_error_and_status_flags(
                        msg_b, check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                    )[0]:
                        other_b_nested_err = True
                    content_b = msg_b.get("content")
                    if isinstance(content_b, list) and any(
                        isinstance(xb, dict)
                        and cli_events.inspect_error_and_status_flags(
                            xb, check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                        )[0]
                        for xb in content_b
                    ):
                        other_b_nested_err = True
            for rk_b in ("result", "response", "output"):
                if rk_b not in event:
                    continue
                res_b = event.get(rk_b)
                if isinstance(res_b, dict) and cli_events.inspect_error_and_status_flags(
                    res_b, check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                )[0]:
                    other_b_nested_err = True
                elif rk_b == "output" and isinstance(res_b, list) and any(
                    isinstance(elb, dict)
                    and cli_events.inspect_error_and_status_flags(
                        elb, check_nested_type=True, allow_recoverable_tool_items=allow_recov_b
                    )[0]
                    for elb in res_b
                ):
                    other_b_nested_err = True
            is_failed_other_b = (failed_b or other_b_nested_err) and cli_events.event_carries_billing_fields(event)
            if kind not in ("result", "complete", "done", None) and not is_failed_other_b:
                continue
            if kind is None and any(x in event for x in ("role", "tool_call_id")) and not is_failed_other_b:
                continue
            oth_bs_ok, oth_bs_val = cli_events.resolve_event_session_scope(event)
            eff_oth_bs_ok = oth_bs_ok and not (
                oth_bs_val is None
                and isinstance(ambient_seq_sess, tuple)
                and ambient_seq_sess
                and ambient_seq_sess[0] == "bad_ambient"
            )
            eff_oth_bs_sess: Any = oth_bs_val if oth_bs_val is not None else ambient_seq_sess
            if not eff_oth_bs_ok:
                key = ("total_anon", anon_idx)
                anon_idx += 1
                sess_tag_otb: Any = ("bad", key)
                event = {**event, "_incomplete_step": True, "_session_scope": sess_tag_otb}
            else:
                key = ("total", eff_oth_bs_sess)
                sess_tag_otb = eff_oth_bs_sess
                event = {**event, "_session_scope": sess_tag_otb}
            raw_explicit_seq_scopes.add(("bad", key) if not oth_bs_ok else oth_bs_val)
            billing_seq_scopes.add(sess_tag_otb)
            if is_failed_other_b:
                event = {**event, "_incomplete_step": True}
        seq.append((key, event))
    if (
        len(explicit_seq_sessions) > 1
        or len(billing_seq_scopes) > 1
        or len(raw_explicit_seq_scopes) > 1
        or bool(cdx_seq_seen_unbound_anon & cdx_seq_seen_explicit)
    ):
        seq = [(k, {**ev_d, "_incomplete_step": True}) for k, ev_d in seq]
    return seq


def _extract_raw_billing_events_by_key(protocol: str, raw_out: str) -> dict[Any, list[dict[str, Any]]]:
    """Group all raw designated billing events by turn/step key before last-wins replacement."""
    grouped: dict[Any, list[dict[str, Any]]] = {}
    for key, event in _extract_raw_billing_events_seq(protocol, raw_out):
        grouped.setdefault(key, []).append(event)
    return grouped


def _extract_cli_billing(
    profile: ModelProfile, raw_out: str, est_in: int, est_out: int, decoded: cli_events.Reply | None = None,
    *,
    _skip_raw_history: bool = False,
    _packing_ub_box: list[float] | None = None,
    _precomputed_activity: tuple[bool, bool, bool] | None = None,
) -> tuple[int, int, int, float | None, float]:
    """Extract structured CLI usage/cost ONLY when cli_args explicitly requests JSON output.

    Returns ``(in_tokens, out_tokens, cached_in_tokens, exact_or_none_cost, min_known_cost)``.
    Handles both OpenAI/Codex format (``cached_input_tokens`` included inside ``input_tokens``)
    and Anthropic format (``cache_read_input_tokens`` reported separately from ``input_tokens``).
    When token split is ambiguous (e.g. ``total_tokens``-only without explicit ``total_cost_usd``),
    ``exact_or_none_cost`` is ``None`` so callers retain the conservative reservation unless
    ``min_known_cost`` already exceeds ``max_budget_usd``.
    """
    if not _cli_requests_json_output(profile.cli_args):
        is_paid_cli = profile_is_paid(profile)
        # Paid non-JSON CLIs have unmeasured token spend: retain reservation (exact_cost=None)
        # and report min_known_cost=0.0 so large stdout logs never fabricate a measured budget overrun.
        return est_in, est_out, 0, (None if is_paid_cli else 0.0), 0.0
    if not raw_out:
        return est_in, est_out, 0, (None if profile_is_paid(profile) else 0.0), 0.0

    decoded = decoded or cli_events.decode(_protocol(profile), raw_out)
    objs = decoded.billing
    truncated_jsonl = decoded.incomplete
    found_usage = False
    unresolved_ambiguity = truncated_jsonl
    malformed_or_conflicting = False
    sum_in = 0
    sum_out = 0
    sum_cached = 0
    disp_in = 0
    disp_out = 0
    disp_cached = 0
    min_extra_usd = 0.0
    step_cost_floor_reduction = 0.0
    explicit_cost_by_sess: dict[Any, float] = {}
    cost_after_tc_by_sess: dict[Any, float] = {}
    running_floor_by_sess: dict[Any, float] = {}
    seen_obj_sessions: set[Any] = set()
    for obj in objs:
        obj_sess = obj.get("_session_scope")
        seen_obj_sessions.add(obj_sess)
        obj_ambiguous = bool(obj.get("_incomplete_step"))
        obj_malformed = bool(obj.get("_step_cost_conflict")) or bool(obj.get("_json_dup_conflict"))
        if isinstance(obj.get("usage"), dict) and obj["usage"].get("_json_dup_conflict"):
            obj_malformed = True
        if obj_malformed:
            obj_ambiguous = True
        obj_usage_cost = 0.0
        has_tc_key = "total_cost_usd" in obj
        raw_tc = obj.get("total_cost_usd")
        tc_valid, tc_clamped = cli_events.safe_nonneg_cost_usd(raw_tc) if has_tc_key else (True, 0.0)
        if has_tc_key and not tc_valid:
            obj_ambiguous = True
            obj_malformed = True
        has_pos_tc = has_tc_key and tc_clamped > 0.0
        has_zero_free_tc = has_tc_key and tc_valid and tc_clamped == 0.0 and not profile_is_paid(profile)
        has_sc_key = "step_cost_usd" in obj
        raw_sc = obj.get("step_cost_usd")
        sc_valid, sc_clamped = cli_events.safe_nonneg_cost_usd(raw_sc) if has_sc_key else (True, 0.0)
        sc_val = sc_clamped if has_sc_key else 0.0
        has_pos_sc = has_sc_key and sc_val > 0.0
        has_zero_free_sc = has_sc_key and sc_valid and sc_val == 0.0 and not profile_is_paid(profile)
        if has_sc_key and not sc_valid:
            obj_ambiguous = True
            obj_malformed = True
        has_mu, mu_cost, mu_in, mu_out, mu_cr, mu_cc, mu_conflict = cli_events.extract_model_usage_floor(obj)
        if mu_conflict:
            obj_ambiguous = True
            obj_malformed = True
        has_n_usd, n_usd_ok, n_usd_fl = cli_events.extract_nested_explicit_usd_floor(obj)
        if has_n_usd and not n_usd_ok:
            obj_ambiguous = True
            obj_malformed = True
        canon_obj_usd = max(
            tc_clamped if has_tc_key else 0.0,
            sc_val if has_sc_key else 0.0,
            mu_cost if has_mu else 0.0,
        )
        if has_n_usd and n_usd_fl > canon_obj_usd + 1e-9:
            has_mu = True
            mu_cost = max(mu_cost, n_usd_fl)
        if "usage" in obj and not isinstance(obj.get("usage"), dict):
            obj_ambiguous = True
            obj_malformed = True
        elif (
            "usage" not in obj
            and not (has_pos_tc or has_zero_free_tc or has_pos_sc or has_zero_free_sc)
            and profile_is_paid(profile)
        ):
            obj_ambiguous = True
            if not has_mu:
                obj_malformed = True
        cli_usage = obj.get("usage")
        if isinstance(cli_usage, dict):
            has_in_alias, in_alias_ok, u_in, _u_in_max = _reconcile_mapping_nonneg_ints(
                cli_usage, ("input_tokens", "prompt_tokens")
            )
            has_out_alias, out_alias_ok, u_out, _u_out_max = _reconcile_mapping_nonneg_ints(
                cli_usage, ("output_tokens", "completion_tokens")
            )
            has_tot_key, tot_alias_ok, u_tot, _u_tot_max = _reconcile_mapping_nonneg_ints(
                cli_usage, ("total_tokens",)
            )
            in_ok = has_in_alias and in_alias_ok
            out_ok = has_out_alias and out_alias_ok
            tot_ok = has_tot_key and tot_alias_ok
            u_tot_floor = u_tot if has_tot_key else 0
            has_tot_floor = tot_ok or (u_tot_floor > 0)
            if (has_in_alias and not in_alias_ok) or (has_out_alias and not out_alias_ok) or (
                has_tot_key and not tot_ok
            ):
                obj_ambiguous = True
                obj_malformed = True
            _has_pos_or_bad_add = any(
                k in cli_usage and (type(cli_usage.get(k)) is not int or cli_usage.get(k) != 0)
                for k in ("cache_read_input_tokens", "cache_creation_input_tokens")
            )
            if not _has_pos_or_bad_add:
                if not has_in_alias and out_ok and tot_ok and u_tot >= u_out:
                    u_in = u_tot - u_out
                    in_ok = True
                if not has_out_alias and in_ok and tot_ok and u_tot >= u_in:
                    u_out = u_tot - u_in
                    out_ok = True
            has_in_floor = in_ok or (has_in_alias and u_in > 0)
            has_out_floor = out_ok or (has_out_alias and u_out > 0)

            # Cached token accounting:
            # 1) Inclusive fields (OpenAI/Codex cached_input_tokens, cached_tokens,
            #    prompt_tokens_details.cached_tokens, input_tokens_details.cached_tokens,
            #    DeepSeek prompt_cache_hit_tokens): already counted inside u_in.
            # 2) Additive fields (Anthropic cache_read_input_tokens): separate from u_in.
            has_incl_cache, incl_cache_ok, incl_cached, det_in_tok, _all_in_max = _reconcile_inclusive_cached_tokens(
                cli_usage, max_in_tokens=(u_in if has_in_floor else 0), has_in_floor=has_in_floor
            )
            if has_incl_cache and not incl_cache_ok:
                obj_ambiguous = True
                obj_malformed = True
                if det_in_tok > (u_in if has_in_floor else 0):
                    u_in = det_in_tok
                    has_in_floor = True
                    in_ok = False
            has_out_det, out_det_ok, det_out_tok = _reconcile_inclusive_output_details(
                cli_usage,
                max_out_tokens=(u_out if has_out_floor else 0),
                include_top_reasoning=False,
            )
            if has_out_det and not out_det_ok:
                obj_ambiguous = True
                obj_malformed = True
                if det_out_tok > (u_out if has_out_floor else 0):
                    u_out = det_out_tok
                    has_out_floor = True
                    out_ok = False
            cli_u_dups = cli_usage.get("_json_dup_keys") if isinstance(cli_usage.get("_json_dup_keys"), dict) else {}
            has_add_key = "cache_read_input_tokens" in cli_usage or isinstance(cli_u_dups.get("cache_read_input_tokens"), list)
            raw_add_cached = cli_usage.get("cache_read_input_tokens")
            add_cands = cli_u_dups["cache_read_input_tokens"] if isinstance(cli_u_dups.get("cache_read_input_tokens"), list) else ([raw_add_cached] if has_add_key else [])
            add_has_ovf = any(_is_oversized_pos_tok_num(x) for x in add_cands)
            add_raw_valid = (not has_add_key) or (not add_has_ovf and _is_safe_nonneg_tok_int(raw_add_cached))
            add_cached = int(raw_add_cached) if (add_raw_valid and has_add_key) else (
                _MAX_SAFE_TOKEN_INT if (has_add_key and (add_has_ovf or _is_oversized_pos_tok_num(raw_add_cached))) else 0
            )
            has_creation_key = "cache_creation_input_tokens" in cli_usage or isinstance(cli_u_dups.get("cache_creation_input_tokens"), list)
            raw_creation = cli_usage["cache_creation_input_tokens"] if "cache_creation_input_tokens" in cli_usage else 0
            creat_cands = cli_u_dups["cache_creation_input_tokens"] if isinstance(cli_u_dups.get("cache_creation_input_tokens"), list) else ([raw_creation] if has_creation_key else [])
            creat_has_ovf = any(_is_oversized_pos_tok_num(x) for x in creat_cands)
            creation_raw_valid = (not has_creation_key) or (not creat_has_ovf and _is_safe_nonneg_tok_int(raw_creation))
            creation = int(raw_creation) if creation_raw_valid else (
                _MAX_SAFE_TOKEN_INT if (has_creation_key and (creat_has_ovf or _is_oversized_pos_tok_num(raw_creation))) else 0
            )
            mixed_cache_paradigms = has_incl_cache and (
                (not add_raw_valid) or (not creation_raw_valid) or (add_cached + creation > 0)
            )
            if not add_raw_valid or not creation_raw_valid or mixed_cache_paradigms:
                obj_ambiguous = True
                obj_malformed = True

            has_reas_key = "reasoning_tokens" in cli_usage or isinstance(cli_u_dups.get("reasoning_tokens"), list)
            raw_reas = cli_usage.get("reasoning_tokens")
            reas_cands = cli_u_dups["reasoning_tokens"] if isinstance(cli_u_dups.get("reasoning_tokens"), list) else ([raw_reas] if has_reas_key else [])
            reas_has_ovf = any(_is_oversized_pos_tok_num(x) for x in reas_cands)
            reas_ok = (not has_reas_key) or (not reas_has_ovf and _is_safe_nonneg_tok_int(raw_reas) and not isinstance(cli_u_dups.get("reasoning_tokens"), list))
            reas_tok = (
                _MAX_SAFE_TOKEN_INT
                if (has_reas_key and (reas_has_ovf or _is_oversized_pos_tok_num(raw_reas)))
                else (
                    max((int(x) for x in reas_cands if _is_safe_nonneg_tok_int(x)), default=0)
                    if has_reas_key
                    else 0
                )
            )
            if has_reas_key and not reas_ok:
                obj_ambiguous = True
                obj_malformed = True
            unmodeled_extra_tok = 0
            raw_unmod = cli_usage.get("_unmodeled_token_fields")
            if isinstance(raw_unmod, dict):
                for uv in raw_unmod.values():
                    if _is_safe_nonneg_tok_int(uv):
                        unmodeled_extra_tok = _clamp_nonneg_tok_int(unmodeled_extra_tok + int(uv))
                        if uv > 0:
                            obj_ambiguous = True
                    else:
                        if _is_oversized_pos_tok_num(uv):
                            unmodeled_extra_tok = _MAX_SAFE_TOKEN_INT
                        obj_ambiguous = True
                        obj_malformed = True
            is_opencode_proto = _protocol(profile) == "opencode"
            has_known_in_tokens = has_in_floor or add_cached > 0 or creation > 0
            if has_known_in_tokens or has_out_floor or reas_tok > 0 or unmodeled_extra_tok > 0:
                found_usage = True
                if (has_incl_cache and not incl_cache_ok) or mixed_cache_paradigms:
                    obj_ambiguous = True
                    obj_malformed = True
                if mixed_cache_paradigms:
                    eff_in = max(u_in if has_in_floor else 0, add_cached + creation)
                    eff_cached = eff_in if _min_input_usd_per_1m(profile) < profile.input_usd_per_1m else 0
                else:
                    if has_incl_cache and not incl_cache_ok:
                        incl_cached = (
                            (u_in if has_in_floor else 0)
                            if _min_input_usd_per_1m(profile) < profile.input_usd_per_1m
                            else 0
                        )
                    eff_in = (u_in if has_in_floor else 0) + add_cached + creation
                    eff_cached = min(eff_in, incl_cached + add_cached)
                if (
                    (_max_input_usd_per_1m(profile) > 0 or profile.reservation_usd is not None)
                    and est_in > 0
                    and not has_pos_tc
                    and not has_pos_sc
                    and not has_mu
                    and (eff_in if has_known_in_tokens else 0) == 0
                ):
                    obj_ambiguous = True
                    if (
                        (u_out if has_out_floor else 0) == 0
                        and reas_tok == 0
                        and unmodeled_extra_tok == 0
                        and (not tot_ok or u_tot == 0)
                    ):
                        obj_malformed = True
                if has_known_in_tokens:
                    disp_in += eff_in
                    disp_cached += eff_cached
                if not in_ok:
                    obj_ambiguous = True
                if has_out_floor:
                    disp_out += u_out
                if not out_ok:
                    obj_ambiguous = True
                comp_sum = (eff_in if has_known_in_tokens else 0) + (u_out if has_out_floor else 0)
                reas_excess = reas_tok if is_opencode_proto else max(0, reas_tok - (u_out if has_out_floor else 0))
                if not is_opencode_proto and reas_excess > 0:
                    obj_ambiguous = True
                sep_extra_tok = reas_excess + unmodeled_extra_tok
                expected_min_tot = comp_sum + sep_extra_tok
                reas_excess_usd = (_clamp_nonneg_tok_int(reas_excess) / 1_000_000.0) * float(profile.output_usd_per_1m)
                base_est_floor = estimate_cost_usd(
                    profile,
                    eff_in if has_known_in_tokens else 0,
                    u_out if has_out_floor else 0,
                    cached_input_tokens=eff_cached if has_known_in_tokens else 0,
                )
                comp_floor = base_est_floor + reas_excess_usd
                min_rate = min(_min_input_usd_per_1m(profile), profile.output_usd_per_1m)
                has_oversized_comp = (
                    (eff_in if has_known_in_tokens else 0) >= _MAX_SAFE_TOKEN_INT
                    or (u_out if has_out_floor else 0) >= _MAX_SAFE_TOKEN_INT
                    or reas_tok >= _MAX_SAFE_TOKEN_INT
                    or unmodeled_extra_tok >= _MAX_SAFE_TOKEN_INT
                    or sep_extra_tok >= _MAX_SAFE_TOKEN_INT
                )
                if has_oversized_comp and profile_is_paid(profile):
                    min_ovf_floor = (_MAX_SAFE_TOKEN_INT / 1_000_000.0) * _min_positive_paid_rate(profile)
                    if comp_floor < min_ovf_floor:
                        comp_floor = min_ovf_floor
                preserve_comp_floor = (
                    has_oversized_comp
                    or bool(cli_usage.get("_json_dup_conflict"))
                    or bool(obj.get("_json_dup_conflict"))
                )
                if tot_ok and u_tot < expected_min_tot:
                    obj_ambiguous = True
                    obj_malformed = True
                    tot_floor = (u_tot / 1_000_000.0) * min_rate
                    sep_floor = comp_floor + (unmodeled_extra_tok / 1_000_000.0) * min_rate
                    obj_usage_cost = sep_floor if preserve_comp_floor else min(sep_floor, tot_floor)
                    min_extra_usd += obj_usage_cost
                else:
                    if has_known_in_tokens:
                        sum_in += eff_in
                        sum_cached += eff_cached
                    if has_out_floor:
                        sum_out += u_out
                    extra_comp_floor = max(0.0, comp_floor - base_est_floor)
                    if extra_comp_floor > 0.0:
                        min_extra_usd += extra_comp_floor
                    obj_usage_cost = comp_floor
                    tot_overflow = has_tot_floor and u_tot_floor >= _MAX_SAFE_TOKEN_INT
                    residual_tot_after_reas = (
                        _MAX_SAFE_TOKEN_INT
                        if tot_overflow
                        else (
                            max(0, u_tot_floor - (comp_sum + reas_excess))
                            if (has_tot_floor and u_tot_floor > comp_sum + reas_excess)
                            else 0
                        )
                    )
                    extra_tok = (
                        _MAX_SAFE_TOKEN_INT
                        if (tot_overflow or unmodeled_extra_tok >= _MAX_SAFE_TOKEN_INT)
                        else max(residual_tot_after_reas, unmodeled_extra_tok)
                    )
                    if reas_excess > 0:
                        obj_ambiguous = True
                    if extra_tok > 0:
                        obj_ambiguous = True
                        eff_extra_rate = (
                            _min_positive_paid_rate(profile)
                            if (extra_tok >= _MAX_SAFE_TOKEN_INT and min_rate <= 0.0 and profile_is_paid(profile))
                            else min_rate
                        )
                        extra_usd = (_clamp_nonneg_tok_int(extra_tok) / 1_000_000.0) * eff_extra_rate
                        min_extra_usd += extra_usd
                        obj_usage_cost += extra_usd
            elif has_tot_floor:
                found_usage = True
                obj_ambiguous = True
                if u_tot_floor == 0 and profile_is_paid(profile) and est_in > 0 and not has_pos_tc:
                    obj_malformed = True
                min_rate = min(_min_input_usd_per_1m(profile), profile.output_usd_per_1m)
                eff_tot_rate = (
                    _min_positive_paid_rate(profile)
                    if (u_tot_floor >= _MAX_SAFE_TOKEN_INT and min_rate <= 0.0 and profile_is_paid(profile))
                    else min_rate
                )
                obj_usage_cost = (_clamp_nonneg_tok_int(u_tot_floor) / 1_000_000.0) * eff_tot_rate
                min_extra_usd += obj_usage_cost
            else:
                obj_ambiguous = True
                if cli_usage or (
                    not (has_pos_tc or has_zero_free_tc or has_pos_sc or has_zero_free_sc)
                    and profile_is_paid(profile)
                ):
                    obj_malformed = True
        if has_sc_key and (sc_valid or sc_val > 0.0):
            if sc_val > 0.0 or not profile_is_paid(profile):
                found_usage = True
            has_token_rates = any(
                (profile.input_usd_per_1m, profile.output_usd_per_1m, profile.cached_input_usd_per_1m)
            )
            if sc_val > obj_usage_cost + 1e-9:
                min_extra_usd += sc_val - obj_usage_cost
                obj_usage_cost = sc_val
                if has_token_rates:
                    obj_ambiguous = True
            elif sc_valid and profile_is_paid(profile) and obj_usage_cost > 0.0 and sc_val + 1e-9 < obj_usage_cost:
                obj_ambiguous = True
                if has_pos_sc and not obj.get("_step_cost_conflict"):
                    step_cost_floor_reduction += obj_usage_cost - sc_val
                    obj_usage_cost = sc_val
        obj_mu_floor = 0.0
        if has_mu:
            found_usage = True
            _pm_found, mu_per_model_sum, _mu_step_unused, _pm_conf = cli_events.price_model_usage_floor(
                obj,
                lambda pm_in, pm_out, pm_cr, pm_cc: estimate_cost_usd(
                    profile,
                    pm_in + pm_cr + pm_cc,
                    pm_out,
                    cached_input_tokens=min(pm_in + pm_cr + pm_cc, pm_cr),
                ),
            )
            mu_floor = max(mu_cost, mu_per_model_sum)
            obj_mu_floor = mu_floor
            if mu_floor > obj_usage_cost + 1e-9:
                min_extra_usd += mu_floor - obj_usage_cost
                obj_usage_cost = mu_floor
                obj_ambiguous = True
        if obj_malformed:
            malformed_or_conflicting = True
        obj_dup_map = obj.get("_json_dup_keys")
        if isinstance(obj_dup_map, dict) and isinstance(obj_dup_map.get("usage"), list):
            base_no_tc = {
                k: v
                for k, v in obj.items()
                if k not in ("total_cost_usd", *cli_events._INTERNAL_DUP_META_KEYS)
            }
            for u_alt in obj_dup_map["usage"]:
                if isinstance(u_alt, dict):
                    _, _, _, _, alt_min = _extract_cli_billing(
                        profile,
                        raw_out,
                        est_in,
                        est_out,
                        cli_events.Reply(billing=[{**base_no_tc, "usage": u_alt, "_incomplete_step": True}]),
                        _skip_raw_history=True,
                    )
                    if alt_min > obj_usage_cost + 1e-9:
                        min_extra_usd += alt_min - obj_usage_cost
                        obj_usage_cost = alt_min
        if has_tc_key and not (has_pos_tc or has_zero_free_tc):
            malformed_or_conflicting = True
            unresolved_ambiguity = True
        sess_run_fl = running_floor_by_sess.get(obj_sess, 0.0)
        sess_exp_tc = explicit_cost_by_sess.get(obj_sess)
        if has_pos_tc:
            tc_f = tc_clamped
            step_explicit_floor = sess_run_fl + (sc_val if has_pos_sc else 0.0)
            explicit_obj_usd = max(obj_mu_floor if has_mu else 0.0, sc_val if has_pos_sc else 0.0)
            min_consistent_tc = max(step_explicit_floor, explicit_obj_usd)
            if sess_exp_tc is not None and tc_f + 1e-9 < sess_exp_tc:
                malformed_or_conflicting = True
                unresolved_ambiguity = True
            if tc_f + 1e-9 < min_consistent_tc:
                malformed_or_conflicting = True
                unresolved_ambiguity = True
            running_floor_by_sess[obj_sess] = max(min_consistent_tc, tc_f)
            explicit_cost_by_sess[obj_sess] = max(sess_exp_tc or 0.0, tc_f)
            cost_after_tc_by_sess[obj_sess] = 0.0
            if bool(obj.get("_incomplete_step")):
                unresolved_ambiguity = True
        else:
            cost_after_tc_by_sess[obj_sess] = cost_after_tc_by_sess.get(obj_sess, 0.0) + obj_usage_cost
            running_floor_by_sess[obj_sess] = sess_run_fl + obj_usage_cost
            if obj_ambiguous:
                unresolved_ambiguity = True
    if len(seen_obj_sessions) > 1:
        unresolved_ambiguity = True
    running_floor = sum(running_floor_by_sess.values())
    if explicit_cost_by_sess:
        explicit_cost: float | None = sum(explicit_cost_by_sess.values())
        cost_after_last_tc = sum(
            cost_after_tc_by_sess.get(sk, 0.0) for sk in explicit_cost_by_sess
        ) + sum(v for sk, v in running_floor_by_sess.items() if sk not in explicit_cost_by_sess)
    else:
        explicit_cost = None
        cost_after_last_tc = sum(cost_after_tc_by_sess.values())

    def _reconcile_replay_history() -> tuple[bool, float]:
        raw_seq = _extract_raw_billing_events_seq(_protocol(profile), raw_out)
        if len(raw_seq) <= len({k for k, _ in raw_seq}):
            return False, 0.0
        had_key_drop = False
        had_incomplete_ev = False

        cached_replay_act = _cli_stream_has_generated_activity(
            _protocol(profile), raw_out, cli_events.Reply()
        )

        def _parts_floor(parts_map: dict[Any, dict[str, Any]]) -> float:
            _, _, _, _, p_min = _extract_cli_billing(
                profile,
                raw_out,
                est_in,
                est_out,
                cli_events.Reply(billing=list(parts_map.values())),
                _skip_raw_history=True,
                _precomputed_activity=cached_replay_act,
            )
            return p_min

        seen_by_key: dict[Any, list[tuple[float | None, float]]] = {}
        max_local_by_key: dict[Any, float] = {}
        max_sc_by_key: dict[Any, float] = {}
        max_tc_by_key: dict[Any, float] = {}
        best_local_obj_by_key: dict[Any, dict[str, Any]] = {}
        live_in_place: dict[Any, dict[str, Any]] = {}
        best_ctx_parts: dict[Any, dict[str, Any]] = {}
        best_ctx_floor = 0.0
        max_prefix_floor = 0.0

        for key, ev_obj in raw_seq:
            _, _, _, _ev_exact, ev_min = _extract_cli_billing(
                profile,
                raw_out,
                est_in,
                est_out,
                cli_events.Reply(billing=[ev_obj]),
                _skip_raw_history=True,
                _precomputed_activity=cached_replay_act,
            )
            ev_no_tc = {k: v for k, v in ev_obj.items() if k != "total_cost_usd"}
            _, _, _, _, ev_local_min = _extract_cli_billing(
                profile,
                raw_out,
                est_in,
                est_out,
                cli_events.Reply(billing=[ev_no_tc]),
                _skip_raw_history=True,
                _precomputed_activity=cached_replay_act,
            )
            raw_ev_sc = ev_obj.get("step_cost_usd")
            _ev_sc_ok, _ev_sc_fl = cli_events.safe_nonneg_cost_usd(raw_ev_sc)
            cur_sc = _ev_sc_fl if _ev_sc_fl > 0.0 else 0.0
            raw_ev_tc = ev_obj.get("total_cost_usd")
            _ev_tc_ok, _ev_tc_fl = cli_events.safe_nonneg_cost_usd(raw_ev_tc)
            cur_tc = _ev_tc_fl if _ev_tc_fl > 0.0 else 0.0

            prior_list = seen_by_key.setdefault(key, [])
            prior_max_local = max_local_by_key.get(key, 0.0)
            prior_max_sc = max_sc_by_key.get(key, 0.0)
            prior_max_tc = max_tc_by_key.get(key, 0.0)
            if prior_list:
                if _ev_exact is None or any(px is None for px, _ in prior_list):
                    had_incomplete_ev = True
                if (
                    ev_min + 1e-9 < max(pm for _, pm in prior_list)
                    or ev_local_min + 1e-9 < prior_max_local
                    or cur_sc + 1e-9 < prior_max_sc
                    or cur_tc + 1e-9 < prior_max_tc
                ):
                    had_key_drop = True
            prior_list.append((_ev_exact, ev_min))
            best_local = max(prior_max_local, ev_local_min)
            best_sc = max(prior_max_sc, cur_sc)
            best_tc = max(prior_max_tc, cur_tc)
            max_local_by_key[key] = best_local
            max_sc_by_key[key] = best_sc
            max_tc_by_key[key] = best_tc
            if ev_local_min + 1e-12 >= prior_max_local and (
                "usage" in ev_no_tc
                or cli_events.extract_model_usage_floor(ev_no_tc)[0]
                or key not in best_local_obj_by_key
            ):
                best_local_obj_by_key[key] = ev_no_tc

            live_in_place[key] = ev_obj
            step_live_floor = _parts_floor(live_in_place)
            if step_live_floor + 1e-9 < max_prefix_floor:
                had_key_drop = True
            max_prefix_floor = max(max_prefix_floor, step_live_floor)

            if key not in best_ctx_parts:
                best_ctx_parts[key] = ev_obj
                best_ctx_floor = max(best_ctx_floor, _parts_floor(best_ctx_parts))
            else:
                best_cand_parts: dict[Any, dict[str, Any]] | None = None
                best_cand_floor = best_ctx_floor
                if (
                    ev_local_min + 1e-9 >= best_local
                    and cur_sc + 1e-9 >= best_sc
                    and cur_tc + 1e-9 >= best_tc
                ):
                    cand_raw = {**best_ctx_parts, key: ev_obj}
                    f_raw = _parts_floor(cand_raw)
                    if f_raw + 1e-9 < best_ctx_floor:
                        had_key_drop = True
                    else:
                        best_cand_parts = cand_raw
                        best_cand_floor = f_raw
                else:
                    had_key_drop = True

                merged_ev = dict(ev_obj)
                best_local_src = best_local_obj_by_key.get(key, {})
                if best_sc > cur_sc + 1e-9:
                    merged_ev["step_cost_usd"] = best_sc
                if "usage" not in merged_ev and "usage" in best_local_src:
                    merged_ev["usage"] = best_local_src["usage"]
                if cli_events.extract_model_usage_floor(best_local_src)[0] and not cli_events.extract_model_usage_floor(merged_ev)[0]:
                    merged_ev["_opencode_mu_raw"] = best_local_src
                cand_merged = {**best_ctx_parts, key: merged_ev}
                f_merged = _parts_floor(cand_merged)
                if f_merged + 1e-9 >= best_cand_floor and (
                    best_cand_parts is None or f_merged > best_cand_floor + 1e-9
                ):
                    best_cand_parts = cand_merged
                    best_cand_floor = max(best_ctx_floor, f_merged)

                if "total_cost_usd" in merged_ev and best_local > cur_tc + 1e-9:
                    merged_no_tc = {k: v for k, v in merged_ev.items() if k != "total_cost_usd"}
                    cand_no_tc = {**best_ctx_parts, key: merged_no_tc}
                    f_no_tc = _parts_floor(cand_no_tc)
                    if f_no_tc > best_cand_floor + 1e-9:
                        best_cand_parts = cand_no_tc
                        best_cand_floor = f_no_tc

                if best_tc > cur_tc + 1e-9:
                    merged_with_tc = {**merged_ev, "total_cost_usd": best_tc}
                    cand_tc = {**best_ctx_parts, key: merged_with_tc}
                    f_tc = _parts_floor(cand_tc)
                    if f_tc + 1e-9 >= best_cand_floor:
                        best_cand_parts = cand_tc
                        best_cand_floor = max(best_cand_floor, f_tc)

                if best_cand_parts is not None:
                    best_ctx_parts = best_cand_parts
                    best_ctx_floor = best_cand_floor

        explicit_step_sum = sum(
            v
            for k, v in max_sc_by_key.items()
            if not (k == "total" or (isinstance(k, tuple) and k and k[0] in ("total", "total_anon")))
        )
        return (had_key_drop or had_incomplete_ev), max(max_prefix_floor, best_ctx_floor, explicit_step_sum)

    def _reconcile_streaming_usage_evidence() -> tuple[bool, int, int, float]:
        proto_s = _protocol(profile)
        try:
            p_all = cli_events.loads_billing_json(raw_out)
            recs_s = p_all if isinstance(p_all, list) else [p_all]
        except ValueError:
            recs_s = []
            for ln in cli_events.split_jsonl_lines(raw_out):
                if ln.strip().startswith("{"):
                    try:
                        recs_s.append(cli_events.loads_billing_json(ln))
                    except ValueError:
                        pass

        prof_in_only = replace(profile, output_usd_per_1m=0.0, reservation_usd=None)
        prof_out_only = replace(
            profile, input_usd_per_1m=0.0, cached_input_usd_per_1m=0.0, reservation_usd=None
        )

        _EXPLICIT_USD_KEYS = ("costUSD", "cost_usd", "total_cost_usd", "step_cost_usd", "cost")

        def _strip_explicit_usd_from_mu(mu_val: Any) -> Any:
            if isinstance(mu_val, list):
                return [_strip_explicit_usd_from_mu(x) for x in mu_val]
            if not isinstance(mu_val, dict):
                return mu_val
            return {
                mk: _strip_explicit_usd_from_mu(mv)
                for mk, mv in mu_val.items()
                if mk not in _EXPLICIT_USD_KEYS
            }

        def _strip_explicit_usd_from_cand(co_d: dict[str, Any], _d: int = 0) -> dict[str, Any]:
            if _d > 16:
                return co_d
            cleaned_co: dict[str, Any] = {}
            for k, v in co_d.items():
                if k in _EXPLICIT_USD_KEYS:
                    continue
                if k in ("modelUsage", "model_usage"):
                    cleaned_co[k] = _strip_explicit_usd_from_mu(v)
                elif k == "_opencode_mu_raw" and isinstance(v, dict):
                    cleaned_co[k] = _strip_explicit_usd_from_cand(v, _d + 1)
                elif k == "_json_dup_keys" and isinstance(v, dict):
                    cleaned_dups: dict[str, Any] = {}
                    for dk, dv in v.items():
                        if dk in _EXPLICIT_USD_KEYS:
                            continue
                        if dk in ("modelUsage", "model_usage") and isinstance(dv, list):
                            cleaned_dups[dk] = [_strip_explicit_usd_from_mu(x) for x in dv]
                        elif dk in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS and isinstance(dv, list):
                            cleaned_dups[dk] = [
                                _strip_explicit_usd_from_cand(x, _d + 1) if isinstance(x, dict) else x
                                for x in dv
                            ]
                        else:
                            cleaned_dups[dk] = dv
                    cleaned_co[k] = cleaned_dups
                elif k in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS and isinstance(v, dict):
                    cleaned_co[k] = _strip_explicit_usd_from_cand(v, _d + 1)
                elif k in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS and isinstance(v, list):
                    cleaned_co[k] = [
                        _strip_explicit_usd_from_cand(x, _d + 1) if isinstance(x, dict) else x
                        for x in v
                    ]
                else:
                    cleaned_co[k] = v
            return cleaned_co

        _STREAM_DIRECT_CACHE_KEYS = (
            "cached_input_tokens",
            "cached_tokens",
            "prompt_cache_hit_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        _STREAM_DETAIL_CONTAINER_KEYS = (
            "prompt_tokens_details",
            "input_tokens_details",
        )

        def _eval_cand_obj(co: dict[str, Any]) -> tuple[bool, int, int, float, float, float, int, int]:
            co_eval = {k: v for k, v in co.items() if k not in ("_incomplete_step", "_stream_cache_omitted")}
            ci, cout, ccached, c_exact, ctot_u = _extract_cli_billing(
                profile, "{}", 0, 0, cli_events.Reply(billing=[co_eval]), _skip_raw_history=True
            )
            co_tok = _strip_explicit_usd_from_cand(co)
            has_mu_in_co_tok = cli_events.extract_model_usage_floor(co_tok)[0]
            if "usage" in co_tok or has_mu_in_co_tok:
                has_mu_c, _, _mu_i_c, mu_o_c, mu_cr_c, _mu_cc_c, _ = cli_events.extract_model_usage_floor(co_tok)
                if has_mu_c:
                    _, mu_eff_in_f, _, _ = cli_events.price_model_usage_floor(
                        co_tok,
                        lambda mi, _mo, mr, mx: float(mi + mr + mx),
                        include_explicit_cost=False,
                    )
                    mu_tot_in = _clamp_nonneg_tok_int(int(round(mu_eff_in_f)))
                    if mu_tot_in > ci:
                        ci = mu_tot_in
                        ccached = min(mu_tot_in, mu_cr_c)
                    if mu_o_c > cout:
                        cout = mu_o_c
                cin_u = _extract_cli_billing(
                    prof_in_only, "{}", 0, 0, cli_events.Reply(billing=[co_tok]), _skip_raw_history=True
                )[4]
                cout_u = _extract_cli_billing(
                    prof_out_only, "{}", 0, 0, cli_events.Reply(billing=[co_tok]), _skip_raw_history=True
                )[4]
                u_d = co_tok.get("usage")
                has_tok = (
                    ci > 0
                    or cout > 0
                    or (
                        isinstance(u_d, dict)
                        and any(
                            k in u_d
                            for k in (
                                "input_tokens",
                                "prompt_tokens",
                                "output_tokens",
                                "completion_tokens",
                                "total_tokens",
                                "cache_read_input_tokens",
                                "cache_creation_input_tokens",
                                "cached_input_tokens",
                                "cached_tokens",
                                "prompt_cache_hit_tokens",
                            )
                        )
                    )
                    or has_mu_c
                )
            else:
                cin_u = 0.0
                cout_u = 0.0
                has_tok = False
            if (
                bool(co.get("_stream_cache_omitted"))
                and c_exact is not None
                and has_tok
                and not has_mu_in_co_tok
                and ci > 0
                and ccached == 0
                and _min_input_usd_per_1m(profile) < float(profile.input_usd_per_1m)
            ):
                cin_u = estimate_cost_usd(prof_in_only, ci, 0, cached_input_tokens=ci)
                ctot_u = estimate_cost_usd(profile, ci, cout, cached_input_tokens=ci)
                return has_tok, ci, cout, cin_u, cout_u, ctot_u, 0, 0
            c_cac_in = max(0, min(ci, ccached)) if has_tok else 0
            c_unc_in = max(0, ci - c_cac_in) if has_tok else 0
            return has_tok, ci, cout, cin_u, cout_u, ctot_u, c_unc_in, c_cac_in

        def _new_unit() -> dict[str, Any]:
            return {
                "has_stream": False,
                "s_in_tok": 0,
                "s_unc_in_tok": 0,
                "s_cac_in_tok": 0,
                "s_out_tok": 0,
                "s_in_usd": 0.0,
                "s_out_usd": 0.0,
                "s_rec_usd": 0.0,
                "req_subs": {},
                "term_req_subs": {},
                "term_bundle_subs": {},
                "term_explicit_rids": set(),
                "has_term": False,
                "t_has_tok": False,
                "t_in_tok": 0,
                "t_unc_in_tok": 0,
                "t_cac_in_tok": 0,
                "t_out_tok": 0,
                "t_in_usd": 0.0,
                "t_out_usd": 0.0,
                "t_local_usd": 0.0,
                "t_explicit_sc_usd": 0.0,
                "t_explicit_usd": 0.0,
                "t_has_sc_red": False,
                "t_nested_contra": False,
                "t_scoped_rid": None,
                "has_tc": False,
                "tc_val": 0.0,
            }

        def _unit_has_any_stream(u_d: dict[str, Any]) -> bool:
            return bool(
                u_d.get("has_stream")
                or any(sub.get("has_stream") for sub in u_d.get("req_subs", {}).values())
            )

        def _extract_local_node_rid(nd_r: dict[str, Any]) -> tuple[bool, bool, str]:
            nd_r_dups = nd_r.get("_json_dup_keys") if isinstance(nd_r.get("_json_dup_keys"), dict) else {}
            if "request_id" in nd_r_dups:
                return True, False, ""
            if "request_id" in nd_r:
                rv = nd_r.get("request_id")
                if isinstance(rv, str) and rv.strip():
                    return True, True, rv.strip()
                return True, False, ""
            return False, True, ""

        def _merge_stream_into_unit(dst: dict[str, Any], src: dict[str, Any]) -> None:
            if src.get("has_stream"):
                dst["has_stream"] = True
                dst["s_in_tok"] = max(dst["s_in_tok"], src["s_in_tok"])
                dst["s_unc_in_tok"] = max(dst["s_unc_in_tok"], src.get("s_unc_in_tok", 0))
                dst["s_cac_in_tok"] = max(dst["s_cac_in_tok"], src.get("s_cac_in_tok", 0))
                dst["s_out_tok"] = max(dst["s_out_tok"], src["s_out_tok"])
                dst["s_in_usd"] = max(dst["s_in_usd"], src["s_in_usd"])
                dst["s_out_usd"] = max(dst["s_out_usd"], src["s_out_usd"])
                dst["s_rec_usd"] = max(dst["s_rec_usd"], src["s_rec_usd"])
            for r_k, r_sub in src.get("req_subs", {}).items():
                if _unit_has_any_stream(r_sub):
                    dst_sub = dst.setdefault("req_subs", {}).setdefault(r_k, _new_unit())
                    _merge_stream_into_unit(dst_sub, r_sub)

        def _add_stream_cand(unit_d: dict[str, Any], co: dict[str, Any]) -> None:
            ht, ci, cout, cin_u, cout_u, ctot_u, c_unc, c_cac = _eval_cand_obj(co)
            if ht or ctot_u > 0.0:
                unit_d["has_stream"] = True
                unit_d["s_in_tok"] = max(unit_d["s_in_tok"], ci)
                unit_d["s_unc_in_tok"] = max(unit_d["s_unc_in_tok"], c_unc)
                unit_d["s_cac_in_tok"] = max(unit_d["s_cac_in_tok"], c_cac)
                unit_d["s_out_tok"] = max(unit_d["s_out_tok"], cout)
                unit_d["s_in_usd"] = max(unit_d["s_in_usd"], cin_u)
                unit_d["s_out_usd"] = max(unit_d["s_out_usd"], cout_u)
                unit_d["s_rec_usd"] = max(unit_d["s_rec_usd"], ctot_u)

        def _record_term_on_unit(
            unit_d: dict[str, Any],
            term_ev: dict[str, Any],
            *,
            raw_term_ev: dict[str, Any] | None = None,
        ) -> None:
            unit_d["has_term"] = True
            has_tc_u_key = "total_cost_usd" in term_ev
            raw_tc_u = term_ev.get("total_cost_usd")
            tc_u_ok, tc_u_fl = cli_events.safe_nonneg_cost_usd(raw_tc_u) if has_tc_u_key else (True, 0.0)
            if has_tc_u_key and not tc_u_ok:
                unit_d["t_nested_contra"] = True
            has_top_tc_u = has_tc_u_key and tc_u_fl > 0.0
            top_tc_val_u = tc_u_fl if has_top_tc_u else 0.0
            if has_top_tc_u:
                unit_d["has_tc"] = True
                unit_d["tc_val"] = max(unit_d["tc_val"], top_tc_val_u)
            ev_no_tc_u = {k: v for k, v in term_ev.items() if k != "total_cost_usd"}
            ht, ti, tout, tin_u, tout_u, tloc_u, t_unc, t_cac = _eval_cand_obj(
                {**ev_no_tc_u, "_incomplete_step": True}
            )
            has_sc_u_key = "step_cost_usd" in term_ev
            raw_sc_u = term_ev.get("step_cost_usd")
            sc_u_ok, sc_u_fl = cli_events.safe_nonneg_cost_usd(raw_sc_u) if has_sc_u_key else (True, 0.0)
            if has_sc_u_key and not sc_u_ok:
                unit_d["t_nested_contra"] = True
            has_pos_sc_u = has_sc_u_key and sc_u_fl > 0.0
            sc_u_val = sc_u_fl if has_pos_sc_u else 0.0
            has_mu_u, mu_cost_u, *_, mu_cf_u = cli_events.extract_model_usage_floor(term_ev)
            if mu_cf_u:
                unit_d["t_nested_contra"] = True
            mu_u_val = max(float(mu_cost_u) if (has_mu_u and mu_cost_u > 0.0) else 0.0, tloc_u if has_mu_u else 0.0)
            unit_d["t_explicit_sc_usd"] = max(unit_d["t_explicit_sc_usd"], sc_u_val)
            unit_d["t_explicit_usd"] = max(unit_d["t_explicit_usd"], sc_u_val, mu_u_val)
            if sc_u_ok and has_pos_sc_u and not term_ev.get("_step_cost_conflict") and sc_u_val + 1e-9 < (tin_u + tout_u):
                unit_d["t_has_sc_red"] = True
            unit_d["t_has_tok"] = unit_d["t_has_tok"] or ht
            unit_d["t_in_tok"] = max(unit_d["t_in_tok"], ti)
            unit_d["t_unc_in_tok"] = max(unit_d["t_unc_in_tok"], t_unc)
            unit_d["t_cac_in_tok"] = max(unit_d["t_cac_in_tok"], t_cac)
            unit_d["t_out_tok"] = max(unit_d["t_out_tok"], tout)
            unit_d["t_in_usd"] = max(unit_d["t_in_usd"], tin_u)
            unit_d["t_out_usd"] = max(unit_d["t_out_usd"], tout_u)
            unit_d["t_local_usd"] = max(unit_d["t_local_usd"], tloc_u)

            nested_only_subs: dict[Any, dict[str, Any]] = {}
            unscoped_nested_u = _new_unit()
            bad_trid_seq = 0
            src_root_ev = raw_term_ev if isinstance(raw_term_ev, dict) else term_ev
            h_root_tr, ok_root_tr, val_root_tr = (
                _extract_local_node_rid(src_root_ev) if proto_s == "codex" else (False, True, "")
            )
            root_loc_floor = max(tloc_u, sc_u_val, mu_u_val)
            if proto_s == "codex":
                rids_ok_ev, rids_set_ev = cli_events.extract_codex_request_ids(src_root_ev)
                if rids_ok_ev and rids_set_ev:
                    unit_d.setdefault("term_explicit_rids", set()).update(rids_set_ev)
                elif not rids_ok_ev:
                    unit_d["t_nested_contra"] = True

            def _scan_nested_term(
                nd_t: dict[str, Any],
                *,
                is_root_t: bool,
                depth_t: int,
                active_trid: Any = None,
            ) -> None:
                nonlocal bad_trid_seq
                nt_t = str(nd_t.get("type") or "").strip().lower()
                nr_t = str(nd_t.get("role") or "").strip().lower()
                if not is_root_t:
                    ign_t = (
                        ("debug", "log", "progress", "tool_result")
                        if proto_s == "opencode"
                        else cli_events._IGNORABLE_EVENT_TYPES
                    )
                    if nt_t in ign_t or nr_t in ("user", "system", "tool", "tool_result", "developer", "human"):
                        return
                eff_trid = active_trid
                if proto_s == "codex" and not is_root_t:
                    h_tr, ok_tr, val_tr = _extract_local_node_rid(nd_t)
                    if h_tr:
                        if ok_tr:
                            eff_trid = val_tr
                        else:
                            bad_trid_seq += 1
                            eff_trid = ("bad_trid", bad_trid_seq)
                            unit_d["t_nested_contra"] = True
                nd_t_dups = nd_t.get("_json_dup_keys") if isinstance(nd_t.get("_json_dup_keys"), dict) else {}
                if not is_root_t:
                    raw_ntcs: list[Any] = []
                    if "total_cost_usd" in nd_t:
                        raw_ntcs.append(nd_t.get("total_cost_usd"))
                    if isinstance(nd_t_dups.get("total_cost_usd"), list):
                        raw_ntcs.extend(nd_t_dups["total_cost_usd"])
                    for ntc in raw_ntcs:
                        ntc_ok, ntc_f = cli_events.safe_nonneg_cost_usd(ntc)
                        if not ntc_ok and ntc is not None:
                            unit_d["t_nested_contra"] = True
                        if ntc_f > 0.0:
                            if (not has_top_tc_u) or abs(ntc_f - top_tc_val_u) > 1e-9:
                                unit_d["t_nested_contra"] = True
                            unit_d["has_tc"] = True
                            unit_d["tc_val"] = max(unit_d["tc_val"], ntc_f)
                    for sc_k in ("step_cost_usd", "cost"):
                        raw_nscs: list[Any] = []
                        if sc_k in nd_t:
                            raw_nscs.append(nd_t.get(sc_k))
                        if isinstance(nd_t_dups.get(sc_k), list):
                            raw_nscs.extend(nd_t_dups[sc_k])
                        for nsc in raw_nscs:
                            nsc_ok, nsc_f = cli_events.safe_nonneg_cost_usd(nsc)
                            if not nsc_ok and nsc is not None:
                                unit_d["t_nested_contra"] = True
                            if nsc_f > 0.0:
                                if (not has_pos_sc_u) or nsc_f > sc_u_val + 1e-9:
                                    unit_d["t_nested_contra"] = True
                                unit_d["t_explicit_sc_usd"] = max(unit_d["t_explicit_sc_usd"], nsc_f)
                                unit_d["t_explicit_usd"] = max(unit_d["t_explicit_usd"], nsc_f)
                                unit_d["t_local_usd"] = max(unit_d["t_local_usd"], nsc_f)
                                if proto_s == "codex":
                                    tsub_sc = (
                                        nested_only_subs.setdefault(eff_trid, _new_unit())
                                        if eff_trid is not None
                                        else unscoped_nested_u
                                    )
                                    tsub_sc["has_stream"] = True
                                    tsub_sc["s_rec_usd"] = max(tsub_sc["s_rec_usd"], nsc_f)
                    if cli_events.extract_model_usage_floor(nd_t)[0]:
                        _, n_mu_c, *_, n_mu_cf = cli_events.extract_model_usage_floor(nd_t)
                        n_mu_pos = float(n_mu_c) if n_mu_c > 0.0 else 0.0
                        n_mu_obj: dict[str, Any] = {"_incomplete_step": True, "_opencode_mu_raw": nd_t}
                        n_ht, n_ti, n_tout, n_tin_u, n_tout_u, n_tloc_u, n_tunc, n_tcac = _eval_cand_obj(n_mu_obj)
                        n_mu_eff_pos = max(n_mu_pos, n_tloc_u)
                        if n_mu_cf or n_mu_eff_pos > mu_u_val + 1e-9:
                            unit_d["t_nested_contra"] = True
                        unit_d["t_explicit_usd"] = max(unit_d["t_explicit_usd"], n_mu_eff_pos)
                        if (not ht) or n_ti > ti or n_tout > tout or n_tloc_u > tloc_u + 1e-9:
                            unit_d["t_nested_contra"] = True
                        unit_d["t_has_tok"] = unit_d["t_has_tok"] or n_ht
                        unit_d["t_in_tok"] = max(unit_d["t_in_tok"], n_ti)
                        unit_d["t_unc_in_tok"] = max(unit_d["t_unc_in_tok"], n_tunc)
                        unit_d["t_cac_in_tok"] = max(unit_d["t_cac_in_tok"], n_tcac)
                        unit_d["t_out_tok"] = max(unit_d["t_out_tok"], n_tout)
                        unit_d["t_in_usd"] = max(unit_d["t_in_usd"], n_tin_u)
                        unit_d["t_out_usd"] = max(unit_d["t_out_usd"], n_tout_u)
                        unit_d["t_local_usd"] = max(unit_d["t_local_usd"], n_tloc_u)
                        if proto_s == "codex" and (n_ht or n_tloc_u > 0.0):
                            tsub_mu = (
                                nested_only_subs.setdefault(eff_trid, _new_unit())
                                if eff_trid is not None
                                else unscoped_nested_u
                            )
                            tsub_mu["has_stream"] = True
                            tsub_mu["s_in_tok"] = max(tsub_mu["s_in_tok"], n_ti)
                            tsub_mu["s_unc_in_tok"] = max(tsub_mu["s_unc_in_tok"], n_tunc)
                            tsub_mu["s_cac_in_tok"] = max(tsub_mu["s_cac_in_tok"], n_tcac)
                            tsub_mu["s_out_tok"] = max(tsub_mu["s_out_tok"], n_tout)
                            tsub_mu["s_in_usd"] = max(tsub_mu["s_in_usd"], n_tin_u)
                            tsub_mu["s_out_usd"] = max(tsub_mu["s_out_usd"], n_tout_u)
                            tsub_mu["s_rec_usd"] = max(tsub_mu["s_rec_usd"], n_tloc_u)
                    n_ud_list: list[dict[str, Any]] = []
                    if isinstance(nd_t.get("usage"), dict):
                        n_ud_list.append(nd_t["usage"])
                    if isinstance(nd_t_dups.get("usage"), list):
                        n_ud_list.extend(x for x in nd_t_dups["usage"] if isinstance(x, dict))
                    if proto_s == "opencode":
                        if isinstance(nd_t.get("tokens"), dict):
                            nu_nt, _ = cli_events.normalize_opencode_tokens_dict(nd_t["tokens"])
                            n_ud_list.append(nu_nt)
                        if isinstance(nd_t_dups.get("tokens"), list):
                            for ta_nt in nd_t_dups["tokens"]:
                                if isinstance(ta_nt, dict):
                                    nu_nta, _ = cli_events.normalize_opencode_tokens_dict(ta_nt)
                                    n_ud_list.append(nu_nta)
                    for nud in n_ud_list:
                        n_ht, n_ti, n_tout, n_tin_u, n_tout_u, n_tloc_u, n_tunc, n_tcac = _eval_cand_obj(
                            {"usage": nud, "_incomplete_step": True}
                        )
                        if (not ht) or n_ti > ti or n_tout > tout or n_tloc_u > tloc_u + 1e-9:
                            unit_d["t_nested_contra"] = True
                        unit_d["t_has_tok"] = unit_d["t_has_tok"] or n_ht
                        unit_d["t_in_tok"] = max(unit_d["t_in_tok"], n_ti)
                        unit_d["t_unc_in_tok"] = max(unit_d["t_unc_in_tok"], n_tunc)
                        unit_d["t_cac_in_tok"] = max(unit_d["t_cac_in_tok"], n_tcac)
                        unit_d["t_out_tok"] = max(unit_d["t_out_tok"], n_tout)
                        unit_d["t_in_usd"] = max(unit_d["t_in_usd"], n_tin_u)
                        unit_d["t_out_usd"] = max(unit_d["t_out_usd"], n_tout_u)
                        unit_d["t_local_usd"] = max(unit_d["t_local_usd"], n_tloc_u)
                        if proto_s == "codex" and (n_ht or n_tloc_u > 0.0):
                            tsub_u = (
                                nested_only_subs.setdefault(eff_trid, _new_unit())
                                if eff_trid is not None
                                else unscoped_nested_u
                            )
                            tsub_u["has_stream"] = True
                            tsub_u["s_in_tok"] = max(tsub_u["s_in_tok"], n_ti)
                            tsub_u["s_unc_in_tok"] = max(tsub_u["s_unc_in_tok"], n_tunc)
                            tsub_u["s_cac_in_tok"] = max(tsub_u["s_cac_in_tok"], n_tcac)
                            tsub_u["s_out_tok"] = max(tsub_u["s_out_tok"], n_tout)
                            tsub_u["s_in_usd"] = max(tsub_u["s_in_usd"], n_tin_u)
                            tsub_u["s_out_usd"] = max(tsub_u["s_out_usd"], n_tout_u)
                            tsub_u["s_rec_usd"] = max(tsub_u["s_rec_usd"], n_tloc_u)
                if depth_t < 16:
                    d_keys = tuple(
                        k_w
                        for k_w in cli_events._NESTED_SCOPE_WRAPPERS
                        if not (is_root_t and proto_s == "opencode" and k_w == "part")
                        and not (is_root_t and proto_s == "agy" and k_w == "result")
                    )
                    for sk_n in d_keys:
                        if isinstance(nd_t.get(sk_n), dict):
                            _scan_nested_term(
                                nd_t[sk_n], is_root_t=False, depth_t=depth_t + 1, active_trid=eff_trid
                            )
                        if isinstance(nd_t_dups.get(sk_n), list):
                            for sa_n in nd_t_dups[sk_n]:
                                if isinstance(sa_n, dict):
                                    _scan_nested_term(
                                        sa_n, is_root_t=False, depth_t=depth_t + 1, active_trid=eff_trid
                                    )
                    l_keys = tuple(
                        k_l
                        for k_l in cli_events._NESTED_LIST_WRAPPERS
                        if not (is_root_t and proto_s == "opencode" and k_l == "parts")
                    )
                    for lk_n in l_keys:
                        lc_n: list[Any] = []
                        if isinstance(nd_t.get(lk_n), list):
                            lc_n.extend(nd_t[lk_n])
                        if isinstance(nd_t_dups.get(lk_n), list):
                            for la_n in nd_t_dups[lk_n]:
                                if isinstance(la_n, list):
                                    lc_n.extend(la_n)
                        for el_n in lc_n:
                            if isinstance(el_n, dict):
                                _scan_nested_term(
                                    el_n, is_root_t=False, depth_t=depth_t + 1, active_trid=eff_trid
                                )

            if isinstance(raw_term_ev, dict):
                _scan_nested_term(raw_term_ev, is_root_t=True, depth_t=0, active_trid=None)
                if proto_s == "codex":
                    term_subs_map = unit_d.setdefault("term_req_subs", {})
                    term_bundles_map = unit_d.setdefault("term_bundle_subs", {})
                    term_rids_set = unit_d.setdefault("term_explicit_rids", set())
                    is_corroborated_cum_echo = False
                    corroborated_from_stream_only = False
                    cand_echo_rid: str | None = (
                        val_root_tr
                        if (h_root_tr and ok_root_tr)
                        else (
                            next(iter(rids_set_ev))
                            if (not h_root_tr and rids_ok_ev and len(rids_set_ev) == 1)
                            else None
                        )
                    )
                    ev_top_usd_cap = max(
                        top_tc_val_u if has_top_tc_u else 0.0,
                        root_loc_floor,
                    )
                    if cand_echo_rid is not None:
                        for c_idx_m, cand_map in enumerate((nested_only_subs, unit_d.get("req_subs", {}))):
                            act_c = {rk: sv for rk, sv in cand_map.items() if sv.get("has_stream")}
                            if cand_echo_rid in act_c and len(act_c) >= 2:
                                c_in = sum(sv["s_in_tok"] for sv in act_c.values())
                                c_out = sum(sv["s_out_tok"] for sv in act_c.values())
                                c_usd = sum(
                                    max(sv["s_rec_usd"], sv["s_in_usd"] + sv["s_out_usd"])
                                    for sv in act_c.values()
                                )
                                same_c = act_c[cand_echo_rid]
                                if (
                                    ht
                                    and ti >= c_in
                                    and tout >= c_out
                                    and ev_top_usd_cap + 1e-9 >= c_usd
                                    and (ti > same_c["s_in_tok"] or tout > same_c["s_out_tok"])
                                ):
                                    is_corroborated_cum_echo = True
                                    corroborated_from_stream_only = c_idx_m == 1
                                    term_rids_set.update(act_c.keys())
                                    break
                    skip_nested_echo_rid = (
                        cand_echo_rid
                        if (
                            corroborated_from_stream_only
                            and cand_echo_rid is not None
                            and set(nested_only_subs.keys()) == {cand_echo_rid}
                        )
                        else None
                    )
                    for rk_n, sub_n in nested_only_subs.items():
                        term_rids_set.add(rk_n)
                        if rk_n == skip_nested_echo_rid:
                            continue
                        if sub_n.get("has_stream"):
                            dst_tn = term_subs_map.setdefault(rk_n, _new_unit())
                            _merge_stream_into_unit(dst_tn, sub_n)
                    has_single_sole_rid = bool(
                        not is_corroborated_cum_echo
                        and (h_root_tr or (rids_ok_ev and len(rids_set_ev) == 1))
                    )
                    if has_single_sole_rid:
                        if h_root_tr:
                            if ok_root_tr:
                                root_rk: Any = val_root_tr
                            else:
                                bad_trid_seq += 1
                                root_rk = ("bad_trid_root", bad_trid_seq)
                                unit_d["t_nested_contra"] = True
                        else:
                            root_rk = next(iter(rids_set_ev))
                        term_rids_set.add(root_rk)
                        if ht or root_loc_floor > 0.0 or unscoped_nested_u.get("has_stream"):
                            dst_tr = term_subs_map.setdefault(root_rk, _new_unit())
                            if ht or root_loc_floor > 0.0:
                                dst_tr["has_stream"] = True
                                dst_tr["s_in_tok"] = max(dst_tr["s_in_tok"], ti)
                                dst_tr["s_unc_in_tok"] = max(dst_tr["s_unc_in_tok"], t_unc)
                                dst_tr["s_cac_in_tok"] = max(dst_tr["s_cac_in_tok"], t_cac)
                                dst_tr["s_out_tok"] = max(dst_tr["s_out_tok"], tout)
                                dst_tr["s_in_usd"] = max(dst_tr["s_in_usd"], tin_u)
                                dst_tr["s_out_usd"] = max(dst_tr["s_out_usd"], tout_u)
                                dst_tr["s_rec_usd"] = max(dst_tr["s_rec_usd"], root_loc_floor)
                            if unscoped_nested_u.get("has_stream"):
                                _merge_stream_into_unit(dst_tr, unscoped_nested_u)
                        if any(rk_n != root_rk for rk_n in nested_only_subs):
                            unit_d["t_nested_contra"] = True
                    elif (
                        not is_corroborated_cum_echo
                        and rids_ok_ev
                        and len(rids_set_ev) >= 2
                    ):
                        ev_act_n = [sv for sv in nested_only_subs.values() if sv.get("has_stream")]
                        ev_n_in = sum(sv["s_in_tok"] for sv in ev_act_n)
                        ev_n_unc_in = sum(sv.get("s_unc_in_tok", 0) for sv in ev_act_n)
                        ev_n_cac_in = sum(sv.get("s_cac_in_tok", 0) for sv in ev_act_n)
                        ev_n_out = sum(sv["s_out_tok"] for sv in ev_act_n)
                        ev_n_in_u = sum(sv["s_in_usd"] for sv in ev_act_n)
                        ev_n_out_u = sum(sv["s_out_usd"] for sv in ev_act_n)
                        ev_n_usd = sum(
                            max(sv["s_rec_usd"], sv["s_in_usd"] + sv["s_out_usd"])
                            for sv in ev_act_n
                        )
                        ev_b_in = max(ti if ht else 0, ev_n_in, unscoped_nested_u["s_in_tok"])
                        ev_b_unc_in = max(t_unc if ht else 0, ev_n_unc_in, unscoped_nested_u.get("s_unc_in_tok", 0))
                        ev_b_cac_in = max(t_cac if ht else 0, ev_n_cac_in, unscoped_nested_u.get("s_cac_in_tok", 0))
                        ev_b_out = max(tout if ht else 0, ev_n_out, unscoped_nested_u["s_out_tok"])
                        ev_b_in_u = max(tin_u if ht else 0.0, ev_n_in_u, unscoped_nested_u["s_in_usd"])
                        ev_b_out_u = max(tout_u if ht else 0.0, ev_n_out_u, unscoped_nested_u["s_out_usd"])
                        ev_b_usd = max(
                            root_loc_floor,
                            ev_n_usd,
                            max(
                                unscoped_nested_u["s_rec_usd"],
                                unscoped_nested_u["s_in_usd"] + unscoped_nested_u["s_out_usd"],
                            ),
                            ev_b_in_u + ev_b_out_u,
                        )
                        if ht or ev_b_in > 0 or ev_b_out > 0 or ev_b_usd > 0.0:
                            dst_tb = term_bundles_map.setdefault(rids_set_ev, _new_unit())
                            dst_tb["has_stream"] = True
                            dst_tb["s_in_tok"] = max(dst_tb["s_in_tok"], ev_b_in)
                            dst_tb["s_unc_in_tok"] = max(dst_tb["s_unc_in_tok"], ev_b_unc_in)
                            dst_tb["s_cac_in_tok"] = max(dst_tb["s_cac_in_tok"], ev_b_cac_in)
                            dst_tb["s_out_tok"] = max(dst_tb["s_out_tok"], ev_b_out)
                            dst_tb["s_in_usd"] = max(dst_tb["s_in_usd"], ev_b_in_u)
                            dst_tb["s_out_usd"] = max(dst_tb["s_out_usd"], ev_b_out_u)
                            dst_tb["s_rec_usd"] = max(dst_tb["s_rec_usd"], ev_b_usd)
                    act_term_subs = {rk: sv for rk, sv in term_subs_map.items() if sv.get("has_stream")}
                    if len(act_term_subs) >= 2:
                        tn_in = sum(s["s_in_tok"] for s in act_term_subs.values())
                        tn_unc_in = sum(s.get("s_unc_in_tok", 0) for s in act_term_subs.values())
                        tn_cac_in = sum(s.get("s_cac_in_tok", 0) for s in act_term_subs.values())
                        tn_out = sum(s["s_out_tok"] for s in act_term_subs.values())
                        tn_in_u = sum(s["s_in_usd"] for s in act_term_subs.values())
                        tn_out_u = sum(s["s_out_usd"] for s in act_term_subs.values())
                        tn_loc_u = sum(
                            max(s["s_rec_usd"], s["s_in_usd"] + s["s_out_usd"])
                            for s in act_term_subs.values()
                        )
                        if (
                            tn_in > unit_d["t_in_tok"]
                            or tn_out > unit_d["t_out_tok"]
                            or tn_loc_u > unit_d["t_local_usd"] + 1e-9
                        ):
                            unit_d["t_nested_contra"] = True
                        unit_d["t_has_tok"] = unit_d["t_has_tok"] or tn_in > 0 or tn_out > 0
                        unit_d["t_in_tok"] = max(unit_d["t_in_tok"], tn_in)
                        unit_d["t_unc_in_tok"] = max(unit_d.get("t_unc_in_tok", 0), tn_unc_in)
                        unit_d["t_cac_in_tok"] = max(unit_d.get("t_cac_in_tok", 0), tn_cac_in)
                        unit_d["t_out_tok"] = max(unit_d["t_out_tok"], tn_out)
                        unit_d["t_in_usd"] = max(unit_d["t_in_usd"], tn_in_u)
                        unit_d["t_out_usd"] = max(unit_d["t_out_usd"], tn_out_u)
                        unit_d["t_local_usd"] = max(unit_d["t_local_usd"], tn_loc_u)

        def _is_model_streaming_usage_node(nd: dict[str, Any]) -> bool:
            nt = str(nd.get("type") or "").strip().lower()
            nr = str(nd.get("role") or "").strip().lower()
            if nt in cli_events._IGNORABLE_EVENT_TYPES or nt in (
                "user",
                "system",
                "human",
                "developer",
                "thread.started",
                "session.started",
                "session.created",
                "turn.started",
                "step_start",
                "step-start",
                "step.started",
                "input_text",
                "input_image",
                "input_audio",
            ):
                return False
            if nr in ("user", "system", "tool", "tool_result", "developer", "human"):
                return False
            p_sub = nd.get("part")
            if isinstance(p_sub, dict):
                pt_sub = str(p_sub.get("type") or "").strip().lower()
                oc_ign_parts = ("debug", "log", "progress", "tool_result", "step_start", "step-start", "step.started")
                gen_ign_parts = (*cli_events._IGNORABLE_EVENT_TYPES, "step_start", "step-start", "step.started")
                if pt_sub in (oc_ign_parts if proto_s == "opencode" else gen_ign_parts):
                    return False
                if proto_s == "opencode" and nt != "step_finish":
                    return True
            if (
                nt
                in (
                    "stream_event",
                    "event",
                    "raw_model_event",
                    "model_event",
                    "chunk",
                    "message_start",
                    "message_delta",
                    "message_stop",
                    "message.updated",
                    "message.completed",
                    "content_block_start",
                    "content_block_delta",
                    "content_block_stop",
                    "assistant",
                    "message",
                    "agent_message",
                    "agent_message_delta",
                    "assistant_message",
                    "item.started",
                    "item.updated",
                    "item.completed",
                    "turn.updated",
                    "turn.in_progress",
                    "turn.delta",
                    "text",
                    "output_text",
                    "reasoning",
                    "thinking",
                    "redacted_thinking",
                    "summary_text",
                    "part.updated",
                    "message.part.updated",
                    "step-finish",
                    "command_execution",
                    "mcp_tool_call",
                    "tool_call",
                    "tool_use",
                    "server_tool_use",
                    "mcp_tool_use",
                    "function_call",
                    "custom_tool_call",
                    "file_change",
                    "web_search",
                )
                or nt.startswith("response.")
                or nt.endswith("_delta")
                or nt.endswith("_call")
                or nr == "assistant"
                or isinstance(nd.get("choices"), list)
            ):
                return True
            return False

        bad_srid_seq = 0

        def _scan_node_usage(
            nd: dict[str, Any],
            target_unit: dict[str, Any],
            *,
            in_streaming_envelope: bool = False,
            depth_u: int = 0,
            active_rid: Any = None,
        ) -> None:
            nonlocal bad_srid_seq, ambig_cdx_open
            nt_cur = str(nd.get("type") or "").strip().lower()
            nr_cur = str(nd.get("role") or "").strip().lower()
            ign_types_here = (
                ("debug", "log", "progress", "tool_result")
                if (proto_s == "opencode" and depth_u > 0)
                else cli_events._IGNORABLE_EVENT_TYPES
            )
            if nt_cur in ign_types_here or nr_cur in (
                "user",
                "system",
                "tool",
                "tool_result",
                "developer",
                "human",
            ):
                return
            eff_rid = active_rid
            if proto_s == "codex":
                h_lr, ok_lr, val_lr = _extract_local_node_rid(nd)
                if h_lr:
                    if ok_lr:
                        eff_rid = val_lr
                    else:
                        bad_srid_seq += 1
                        eff_rid = ("bad_rid", bad_srid_seq)
                        ambig_cdx_open = True
            nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
            allow_here = in_streaming_envelope or _is_model_streaming_usage_node(nd)
            if allow_here:
                cand_objs: list[dict[str, Any]] = []
                if isinstance(nd.get("usage"), dict):
                    nd_u_dict = nd["usage"]
                    nd_u_dups = (
                        nd_u_dict.get("_json_dup_keys")
                        if isinstance(nd_u_dict.get("_json_dup_keys"), dict)
                        else {}
                    )
                    has_detail_cache_evidence = False
                    for det_k in _STREAM_DETAIL_CONTAINER_KEYS:
                        if det_k in nd_u_dups:
                            has_detail_cache_evidence = True
                            break
                        if det_k in nd_u_dict:
                            det_v = nd_u_dict[det_k]
                            if not isinstance(det_v, dict) or bool(det_v.get("_json_dup_conflict")):
                                has_detail_cache_evidence = True
                                break
                            det_v_dups = (
                                det_v.get("_json_dup_keys")
                                if isinstance(det_v.get("_json_dup_keys"), dict)
                                else {}
                            )
                            if "cached_tokens" in det_v or "cached_tokens" in det_v_dups:
                                has_detail_cache_evidence = True
                                break
                    omits_cache = (
                        proto_s not in ("claude", "opencode")
                        and not bool(nd.get("_json_dup_conflict"))
                        and "usage" not in nd_dups
                        and not bool(nd_u_dict.get("_json_dup_conflict"))
                        and not any(ck in nd_u_dict or ck in nd_u_dups for ck in _STREAM_DIRECT_CACHE_KEYS)
                        and not has_detail_cache_evidence
                    )
                    cand_objs.append(
                        {"usage": nd_u_dict, "_incomplete_step": True, "_stream_cache_omitted": omits_cache}
                    )
                if isinstance(nd_dups.get("usage"), list):
                    for ua in nd_dups["usage"]:
                        if isinstance(ua, dict):
                            cand_objs.append({"usage": ua, "_incomplete_step": True})
                if proto_s == "opencode":
                    if isinstance(nd.get("tokens"), dict):
                        nu_oc, _ = cli_events.normalize_opencode_tokens_dict(nd["tokens"])
                        cand_objs.append({"usage": nu_oc, "_incomplete_step": True})
                    if isinstance(nd_dups.get("tokens"), list):
                        for ta_oc in nd_dups["tokens"]:
                            if isinstance(ta_oc, dict):
                                nu_oc_a, _ = cli_events.normalize_opencode_tokens_dict(ta_oc)
                                cand_objs.append({"usage": nu_oc_a, "_incomplete_step": True})
                if cli_events.extract_model_usage_floor(nd)[0]:
                    mu_cand: dict[str, Any] = {"_incomplete_step": True, "_opencode_mu_raw": nd}
                    cand_objs.append(mu_cand)
                for ck_u in ("total_cost_usd", "step_cost_usd", "cost"):
                    raw_cvals: list[Any] = []
                    if ck_u in nd:
                        raw_cvals.append(nd.get(ck_u))
                    if isinstance(nd_dups.get(ck_u), list):
                        raw_cvals.extend(nd_dups[ck_u])
                    for cv_u in raw_cvals:
                        cv_ok, cv_fl = cli_events.safe_nonneg_cost_usd(cv_u)
                        if not cv_ok and cv_u is not None:
                            ambig_cdx_open = True
                        if cv_fl > 0.0:
                            cand_objs.append(
                                {
                                    ("total_cost_usd" if ck_u == "total_cost_usd" else "step_cost_usd"): cv_fl,
                                    "_incomplete_step": True,
                                }
                            )
                dest_unit = (
                    target_unit.setdefault("req_subs", {}).setdefault(eff_rid, _new_unit())
                    if (proto_s == "codex" and eff_rid is not None and cand_objs)
                    else target_unit
                )
                for co in cand_objs:
                    _add_stream_cand(dest_unit, co)
            next_env = in_streaming_envelope or _is_model_streaming_usage_node(nd)
            if depth_u < 16:
                for sub_k in cli_events._NESTED_SCOPE_WRAPPERS:
                    if isinstance(nd.get(sub_k), dict):
                        _scan_node_usage(
                            nd[sub_k],
                            target_unit,
                            in_streaming_envelope=next_env,
                            depth_u=depth_u + 1,
                            active_rid=eff_rid,
                        )
                    if isinstance(nd_dups.get(sub_k), list):
                        for sa in nd_dups[sub_k]:
                            if isinstance(sa, dict):
                                _scan_node_usage(
                                    sa,
                                    target_unit,
                                    in_streaming_envelope=next_env,
                                    depth_u=depth_u + 1,
                                    active_rid=eff_rid,
                                )
                for l_k in cli_events._NESTED_LIST_WRAPPERS:
                    l_cands: list[Any] = []
                    if isinstance(nd.get(l_k), list):
                        l_cands.extend(nd[l_k])
                    if isinstance(nd_dups.get(l_k), list):
                        for la in nd_dups[l_k]:
                            if isinstance(la, list):
                                l_cands.extend(la)
                    for elem in l_cands:
                        if isinstance(elem, dict):
                            _scan_node_usage(
                                elem,
                                target_unit,
                                in_streaming_envelope=next_env or (l_k == "choices"),
                                depth_u=depth_u + 1,
                                active_rid=eff_rid,
                            )

        def _find_codex_turn_on_record(
            nd: dict[str, Any], depth_t: int = 0, *, allow_rid_fb: bool = True
        ) -> tuple[bool, bool, str]:
            return cli_events.find_codex_turn_id_on_event(
                nd, depth_t, allow_request_id_fallback=allow_rid_fb
            )

        def _extract_other_msg_id(nd: dict[str, Any]) -> tuple[bool, str | None]:
            nt_m = str(nd.get("type") or "").strip().lower()
            is_ms = nt_m == "message_start"
            mid_v: Any = None
            if isinstance(nd.get("message"), dict):
                mid_v = nd["message"].get("id")
            elif nt_m in ("assistant", "message") and str(nd.get("role") or "assistant").strip().lower() == "assistant":
                mid_v = nd.get("id")
            if isinstance(nd.get("event"), dict):
                ev_sub = nd["event"]
                if str(ev_sub.get("type") or "").strip().lower() == "message_start":
                    is_ms = True
                if mid_v is None:
                    _, sub_mid = _extract_other_msg_id(ev_sub)
                    mid_v = sub_mid
            return is_ms, (mid_v.strip() if isinstance(mid_v, str) and mid_v.strip() else None)

        def _extract_oc_mid(nd: dict[str, Any]) -> tuple[bool, str | None]:
            p_d = nd.get("part") if isinstance(nd.get("part"), dict) else None
            cands_m: list[str] = []
            for c_d in ([nd, p_d] if p_d is not None else [nd]):
                c_dups = c_d.get("_json_dup_keys") if isinstance(c_d.get("_json_dup_keys"), dict) else {}
                for mk_o in ("messageID", "message_id"):
                    if mk_o in c_d:
                        mv_o = c_d.get(mk_o)
                        if not isinstance(mv_o, str) or not mv_o.strip():
                            return False, None
                        cands_m.append(mv_o.strip())
                    if isinstance(c_dups.get(mk_o), list):
                        for amv in c_dups[mk_o]:
                            if not isinstance(amv, str) or not amv.strip():
                                return False, None
                            cands_m.append(amv.strip())
            if not cands_m:
                return True, None
            if len(set(cands_m)) != 1:
                return False, None
            return True, cands_m[0]

        amb_u_sess: Any = None
        u_ctr = 0
        # Per-session ordered unit lists for codex/opencode, or session dicts for other protocols
        step_units_by_sess: dict[Any, list[Any]] = {}
        step_unit_map: dict[Any, dict[str, Any]] = {}
        open_cdx_ep_by_sess: dict[Any, Any] = {}
        cdx_u_anon_epoch: dict[Any, int] = {}
        cdx_u_anon_done: dict[Any, bool] = {}
        cdx_u_open_tids: dict[Any, list[Any]] = {}
        cdx_u_done_tids: dict[Any, set[str]] = {}
        cdx_u_anon_bound_tids: set[tuple[Any, str]] = set()
        cdx_u_explicit_done_tids: set[tuple[Any, str]] = set()
        cdx_u_last_anon_bound: dict[Any, str | None] = {}
        cdx_u_req_tracker = cli_events.CodexTurnRequestTracker()
        oc_open_uk_by_sess: dict[Any, Any] = {}
        oc_unit_mid: dict[Any, Any] = {}
        oc_id_to_uk: dict[Any, Any] = {}
        other_sessions: dict[Any, dict[str, Any]] = {}

        def _ensure_step_unit(s_key: Any, u_key: Any) -> dict[str, Any]:
            if u_key not in step_unit_map:
                step_unit_map[u_key] = _new_unit()
                step_units_by_sess.setdefault(s_key, []).append(u_key)
            return step_unit_map[u_key]

        ambig_cdx_open = False
        for raw_rec_s in recs_s:
            if not isinstance(raw_rec_s, dict):
                continue
            rec_s = raw_rec_s
            k_s = cli_events.resolve_protocol_event_kind(proto_s, rec_s)
            if (
                proto_s == "agy"
                and k_s in ("result", "complete", "done", "error", "turn.failed")
                and isinstance(rec_s.get("result"), dict)
            ):
                was_agy_e = k_s in ("error", "turn.failed")
                rec_s = cli_events.flatten_agy_result_envelope(rec_s, rec_s["result"])
                k_s = "error" if was_agy_e else "result"
            if k_s in cli_events._IGNORABLE_EVENT_TYPES or k_s == cli_events._INTERNAL_BILLING_NOTICE_KIND:
                continue

            raw_p_s = raw_rec_s.get("part") if isinstance(raw_rec_s.get("part"), dict) else None
            rs_ok, rs_val = cli_events.resolve_event_session_scope(raw_rec_s, part=raw_p_s)
            if not rs_ok:
                u_ctr += 1
                amb_u_sess = ("bad_amb", u_ctr)
                eff_s_u: Any = amb_u_sess
            elif rs_val is not None:
                amb_u_sess = rs_val
                eff_s_u = rs_val
            else:
                eff_s_u = amb_u_sess

            is_typeless_b = (
                proto_s not in ("codex", "opencode")
                and k_s is None
                and not any(x in rec_s for x in ("role", "tool_call_id"))
                and cli_events.event_carries_billing_fields(rec_s)
            )
            is_top_b = (
                (proto_s == "codex" and k_s == "turn.completed")
                or (proto_s == "opencode" and k_s == "step_finish")
                or (proto_s not in ("codex", "opencode") and (k_s in ("result", "complete", "done") or is_typeless_b))
                or (k_s in ("turn.failed", "error") and cli_events.event_carries_billing_fields(rec_s))
            )

            if (
                not is_top_b
                and k_s in ("thread.started", "session.started", "session.created", "system")
                and not cli_events.event_carries_billing_fields(rec_s)
            ):
                continue

            if proto_s == "codex":
                open_u_tids = cdx_u_open_tids.setdefault(eff_s_u, {})
                if not is_top_b and k_s not in ("thread.started", "session.started", "session.created", "system"):
                    cdx_u_last_anon_bound[eff_s_u] = None
                    if cdx_u_anon_done.get(eff_s_u, False):
                        cdx_u_anon_epoch[eff_s_u] = cdx_u_anon_epoch.get(eff_s_u, 0) + 1
                        cdx_u_anon_done[eff_s_u] = False
                if k_s == "turn.started":
                    f_t, ok_t, tid_t = _find_codex_turn_on_record(rec_s, allow_rid_fb=True)
                    if f_t and ok_t:
                        if len(open_u_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_u_tids:
                            open_u_tids.clear()
                        if tid_t not in cdx_u_done_tids.get(eff_s_u, set()) and tid_t not in open_u_tids:
                            open_u_tids[tid_t] = None
                        uk_ts: Any = ("id", eff_s_u, tid_t)
                        open_cdx_ep_by_sess[eff_s_u] = uk_ts
                        u_ts_obj: dict[str, Any] | None = _ensure_step_unit(eff_s_u, uk_ts)
                    else:
                        if f_t and not ok_t:
                            ambig_cdx_open = True
                            open_u_tids.setdefault(cli_events._CDX_SENTINEL_BAD_TID, None)
                        elif not open_u_tids:
                            open_u_tids[cli_events._CDX_SENTINEL_UNTAGGED_TS] = None
                        else:
                            open_u_tids.setdefault(cli_events._CDX_SENTINEL_COMPETING_UNTAGGED, None)
                        u_ctr += 1
                        uk_ts = ("ep", eff_s_u, u_ctr)
                        open_cdx_ep_by_sess[eff_s_u] = uk_ts
                        u_ts_obj = None
                    if cli_events.event_carries_billing_fields(rec_s):
                        _ts_rid_ok, ts_rid = cli_events.extract_codex_request_id(rec_s)
                        if cli_events.has_malformed_codex_ids(rec_s):
                            ambig_cdx_open = True
                        tmp_ts_u = _new_unit()
                        _scan_node_usage(
                            rec_s,
                            tmp_ts_u,
                            in_streaming_envelope=True,
                            active_rid=(ts_rid if _ts_rid_ok else None),
                        )
                        if _unit_has_any_stream(tmp_ts_u):
                            if u_ts_obj is None:
                                u_ts_obj = _ensure_step_unit(eff_s_u, uk_ts)
                            _merge_stream_into_unit(u_ts_obj, tmp_ts_u)
                    continue
                if not is_top_b:
                    f_t, ok_t, tid_t = _find_codex_turn_on_record(rec_s, allow_rid_fb=False)
                    if f_t:
                        if ok_t:
                            if len(open_u_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_u_tids:
                                open_u_tids.clear()
                            if tid_t not in cdx_u_done_tids.get(eff_s_u, set()) and tid_t not in open_u_tids:
                                open_u_tids[tid_t] = None
                            uk_c: Any = ("id", eff_s_u, tid_t)
                            if uk_c not in step_unit_map or not step_unit_map[uk_c]["has_term"]:
                                open_cdx_ep_by_sess[eff_s_u] = uk_c
                        else:
                            ambig_cdx_open = True
                            open_u_tids.setdefault(cli_events._CDX_SENTINEL_BAD_TID, None)
                            u_ctr += 1
                            uk_c = ("anon", eff_s_u, u_ctr)
                    else:
                        if eff_s_u not in open_cdx_ep_by_sess:
                            u_ctr += 1
                            open_cdx_ep_by_sess[eff_s_u] = ("ep", eff_s_u, u_ctr)
                        uk_c = open_cdx_ep_by_sess[eff_s_u]
                    _crid_ok, crid_val = cli_events.extract_codex_request_id(rec_s)
                    tmp_stream_u = _new_unit()
                    _scan_node_usage(
                        rec_s,
                        tmp_stream_u,
                        in_streaming_envelope=bool(
                            k_s in ("thread.started", "session.started", "session.created", "system")
                            and cli_events.event_carries_billing_fields(rec_s)
                        ),
                        active_rid=(crid_val if _crid_ok else None),
                    )
                    if _unit_has_any_stream(tmp_stream_u):
                        u_obj = _ensure_step_unit(eff_s_u, uk_c)
                        _merge_stream_into_unit(u_obj, tmp_stream_u)
                else:
                    cur_u_ep = cdx_u_anon_epoch.get(eff_s_u, 0)
                    id_ok_b, raw_tk_b, _ = cli_events.resolve_codex_turn_key(
                        rec_s, 0, include_session=False, default_epoch=cur_u_ep
                    )
                    urid_for_unit: str | None = None
                    if not id_ok_b or not rs_ok:
                        cdx_u_last_anon_bound[eff_s_u] = None
                        u_ctr += 1
                        uk_b: Any = ("anon", eff_s_u, u_ctr)
                        if cdx_u_anon_done.get(eff_s_u, False):
                            cdx_u_anon_epoch[eff_s_u] = cdx_u_anon_epoch.get(eff_s_u, 0) + 1
                            cdx_u_anon_done[eff_s_u] = False
                    elif isinstance(raw_tk_b, tuple) and len(raw_tk_b) == 2 and raw_tk_b[0] == "codex_id":
                        tid_ub = str(raw_tk_b[1])
                        cdx_u_last_anon_bound[eff_s_u] = None
                        uk_b = ("id", eff_s_u, tid_ub)
                        _urids_ok, urids_fin, _is_mixed_utid = cdx_u_req_tracker.observe_terminal(
                            eff_s_u, tid_ub, rec_s
                        )
                        if _urids_ok and len(urids_fin) == 1:
                            urid_for_unit = next(iter(urids_fin))
                        if _is_mixed_utid:
                            ambig_cdx_open = True
                        if cdx_u_anon_done.get(eff_s_u, False):
                            cdx_u_anon_epoch[eff_s_u] = cdx_u_anon_epoch.get(eff_s_u, 0) + 1
                            cdx_u_anon_done[eff_s_u] = False
                        if len(open_u_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_u_tids:
                            open_u_tids.clear()
                        open_u_tids.pop(tid_ub, None)
                        cdx_u_done_tids.setdefault(eff_s_u, set()).add(tid_ub)
                        cdx_u_explicit_done_tids.add((eff_s_u, tid_ub))
                        if (eff_s_u, tid_ub) in cdx_u_anon_bound_tids:
                            ambig_cdx_open = True
                    else:
                        last_ubound = cdx_u_last_anon_bound.get(eff_s_u)
                        if last_ubound is not None:
                            uk_b = ("id", eff_s_u, last_ubound)
                            if (eff_s_u, last_ubound) in cdx_u_explicit_done_tids:
                                ambig_cdx_open = True
                        elif len(open_u_tids) == 1 and isinstance(next(iter(open_u_tids)), str):
                            bound_utid = next(iter(open_u_tids))
                            del open_u_tids[bound_utid]
                            uk_b = ("id", eff_s_u, bound_utid)
                            cdx_u_done_tids.setdefault(eff_s_u, set()).add(bound_utid)
                            cdx_u_anon_bound_tids.add((eff_s_u, bound_utid))
                            cdx_u_last_anon_bound[eff_s_u] = bound_utid
                            if (eff_s_u, bound_utid) in cdx_u_explicit_done_tids:
                                ambig_cdx_open = True
                        else:
                            if open_u_tids and not (
                                len(open_u_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_u_tids
                            ):
                                ambig_cdx_open = True
                            if len(open_u_tids) == 1 and cli_events._CDX_SENTINEL_UNTAGGED_TS in open_u_tids:
                                open_u_tids.clear()
                            uk_b = ("default", eff_s_u, cur_u_ep)
                            cdx_u_anon_done[eff_s_u] = True
                    was_already_term_b = uk_b in step_unit_map and step_unit_map[uk_b]["has_term"]
                    cur_open_ep = open_cdx_ep_by_sess.get(eff_s_u)
                    unterm_uks = [
                        k_un
                        for k_un in step_units_by_sess.get(eff_s_u, [])
                        if k_un != uk_b
                        and k_un in step_unit_map
                        and not step_unit_map[k_un]["has_term"]
                        and _unit_has_any_stream(step_unit_map[k_un])
                    ]
                    u_obj_b = _ensure_step_unit(eff_s_u, uk_b)
                    if urid_for_unit is not None:
                        u_obj_b["t_scoped_rid"] = urid_for_unit
                    merge_src_uk: Any = None
                    if not was_already_term_b:
                        if (
                            cur_open_ep is not None
                            and cur_open_ep != uk_b
                            and isinstance(cur_open_ep, tuple)
                            and cur_open_ep[0] == "ep"
                            and cur_open_ep in step_unit_map
                            and not step_unit_map[cur_open_ep]["has_term"]
                        ):
                            merge_src_uk = cur_open_ep
                        elif isinstance(uk_b, tuple) and uk_b[0] == "default":
                            if len(unterm_uks) == 1:
                                merge_src_uk = unterm_uks[0]
                            elif len(unterm_uks) >= 2:
                                ambig_cdx_open = True
                                if cur_open_ep in unterm_uks:
                                    merge_src_uk = cur_open_ep
                    if merge_src_uk is not None and merge_src_uk in step_unit_map:
                        ep_src = step_unit_map.pop(merge_src_uk)
                        if eff_s_u in step_units_by_sess and merge_src_uk in step_units_by_sess[eff_s_u]:
                            step_units_by_sess[eff_s_u].remove(merge_src_uk)
                        _merge_stream_into_unit(u_obj_b, ep_src)
                    _record_term_on_unit(u_obj_b, rec_s, raw_term_ev=rec_s)
                    u_ctr += 1
                    open_cdx_ep_by_sess[eff_s_u] = ("ep", eff_s_u, u_ctr)
            elif proto_s == "opencode":
                p_oc = rec_s.get("part")
                p_oc_is_d = isinstance(p_oc, dict)
                p_oc_type = str(p_oc.get("type") or "").strip().lower() if p_oc_is_d else ""
                is_oc_start = k_s in ("step_start", "step-start", "step.started") or p_oc_type in (
                    "step_start",
                    "step-start",
                    "step.started",
                )
                mid_ok_o, mid_val_o = _extract_oc_mid(rec_s)
                oc_mid_tag: Any = ("bad_mid", u_ctr := u_ctr + 1) if not mid_ok_o else mid_val_o
                if is_oc_start and not is_top_b:
                    u_ctr += 1
                    uk_o: Any = ("oc_step", eff_s_u, u_ctr)
                    oc_open_uk_by_sess[eff_s_u] = uk_o
                    oc_unit_mid[uk_o] = oc_mid_tag
                    u_oc_start = _ensure_step_unit(eff_s_u, uk_o)
                    if cli_events.event_carries_billing_fields(rec_s):
                        _scan_node_usage(rec_s, u_oc_start, in_streaming_envelope=True)
                    continue
                if not is_top_b:
                    cur_uk_o = oc_open_uk_by_sess.get(eff_s_u)
                    if cur_uk_o is not None and cur_uk_o in step_unit_map and not step_unit_map[cur_uk_o]["has_term"]:
                        prev_m = oc_unit_mid.get(cur_uk_o)
                        if prev_m is None and mid_ok_o and mid_val_o is not None:
                            oc_unit_mid[cur_uk_o] = mid_val_o
                            uk_o = cur_uk_o
                        elif prev_m == oc_mid_tag or (mid_ok_o and mid_val_o is None):
                            uk_o = cur_uk_o
                        else:
                            u_ctr += 1
                            uk_o = ("oc_step", eff_s_u, u_ctr)
                            oc_open_uk_by_sess[eff_s_u] = uk_o
                            oc_unit_mid[uk_o] = oc_mid_tag
                    else:
                        u_ctr += 1
                        uk_o = ("oc_step", eff_s_u, u_ctr)
                        oc_open_uk_by_sess[eff_s_u] = uk_o
                        oc_unit_mid[uk_o] = oc_mid_tag
                    u_obj_o = _ensure_step_unit(eff_s_u, uk_o)
                    _scan_node_usage(
                        rec_s,
                        u_obj_o,
                        in_streaming_envelope=bool(
                            k_s in ("thread.started", "session.started", "session.created", "system")
                            and cli_events.event_carries_billing_fields(rec_s)
                        ),
                    )
                else:
                    it_o = p_oc if p_oc_is_d else {}
                    nu_o, alt_o, cok_o, uconf_o = cli_events.normalize_opencode_usage_candidates(it_o, rec_s)
                    hsc_o, rsc_o, scc_o = cli_events.reconcile_opencode_step_cost(it_o, rec_s)
                    htc_o, rtc_o, tcc_o = cli_events.reconcile_opencode_total_cost(it_o, rec_s)
                    id_ok_o, id_str_o = cli_events.resolve_opencode_step_id(it_o, rec_s, part_is_dict=p_oc_is_d)
                    norm_ev_o: dict[str, Any] = {"_incomplete_step": True}
                    if nu_o is not None:
                        norm_ev_o["usage"] = nu_o
                        if alt_o:
                            norm_ev_o["_json_dup_keys"] = {"usage": alt_o}
                    if uconf_o or not cok_o:
                        norm_ev_o["_json_dup_conflict"] = True
                    if hsc_o:
                        norm_ev_o["step_cost_usd"] = rsc_o
                    if htc_o:
                        norm_ev_o["total_cost_usd"] = rtc_o
                    if scc_o or tcc_o:
                        norm_ev_o["_step_cost_conflict"] = True

                    id_lookup = (eff_s_u, id_str_o) if (id_ok_o and rs_ok) else None
                    if id_lookup is not None and id_lookup in oc_id_to_uk:
                        uk_fin_o = oc_id_to_uk[id_lookup]
                    else:
                        matched_uk_o: Any = None
                        for cand_uk in reversed(step_units_by_sess.get(eff_s_u, [])):
                            if step_unit_map[cand_uk]["has_term"]:
                                continue
                            c_mid = oc_unit_mid.get(cand_uk)
                            if isinstance(c_mid, tuple) and c_mid and c_mid[0] == "bad_mid":
                                continue
                            if not mid_ok_o:
                                continue
                            if c_mid is not None and mid_val_o != c_mid:
                                continue
                            matched_uk_o = cand_uk
                            break
                        if matched_uk_o is not None:
                            uk_fin_o = matched_uk_o
                        elif id_lookup is not None:
                            uk_fin_o = ("oc_id_u", eff_s_u, id_str_o)
                        else:
                            u_ctr += 1
                            uk_fin_o = ("oc_anon_u", eff_s_u, u_ctr)
                        if id_lookup is not None:
                            oc_id_to_uk[id_lookup] = uk_fin_o
                    u_obj_fo = _ensure_step_unit(eff_s_u, uk_fin_o)
                    _record_term_on_unit(u_obj_fo, norm_ev_o, raw_term_ev=raw_rec_s)
                    if oc_open_uk_by_sess.get(eff_s_u) == uk_fin_o:
                        oc_open_uk_by_sess.pop(eff_s_u, None)
            else:
                sess_d = other_sessions.setdefault(
                    eff_s_u,
                    {
                        "subs": [],
                        "cur_sub": None,
                        "cur_mid": None,
                        "saw_ms": False,
                        "term": _new_unit(),
                    },
                )
                r_role = str(rec_s.get("role") or "").strip().lower()
                if not is_top_b and (
                    k_s in ("user", "tool_result", "human") or r_role in ("user", "tool", "tool_result", "human")
                ):
                    sess_d["cur_sub"] = None
                    sess_d["cur_mid"] = None
                    sess_d["saw_ms"] = False
                    continue
                if not is_top_b:
                    is_ms, ev_mid = _extract_other_msg_id(rec_s)
                    need_new_sub = (
                        sess_d["cur_sub"] is None
                        or (
                            is_ms
                            and sess_d["saw_ms"]
                            and (ev_mid is None or sess_d["cur_mid"] is None or ev_mid != sess_d["cur_mid"])
                        )
                        or (ev_mid is not None and sess_d["cur_mid"] is not None and ev_mid != sess_d["cur_mid"])
                    )
                    if need_new_sub:
                        sub_u = _new_unit()
                        sess_d["subs"].append(sub_u)
                        sess_d["cur_sub"] = sub_u
                        sess_d["cur_mid"] = ev_mid
                        sess_d["saw_ms"] = is_ms
                    else:
                        if is_ms:
                            sess_d["saw_ms"] = True
                        if ev_mid is not None and sess_d["cur_mid"] is None:
                            sess_d["cur_mid"] = ev_mid
                    _scan_node_usage(rec_s, sess_d["cur_sub"])
                else:
                    _record_term_on_unit(sess_d["term"], rec_s, raw_term_ev=rec_s)
                    sess_d["cur_sub"] = None
                    sess_d["cur_mid"] = None
                    sess_d["saw_ms"] = False

        has_contra = ambig_cdx_open
        total_rec_in = 0
        total_rec_out = 0
        total_rec_usd = 0.0
        total_packing_ub_extra_usd = 0.0

        if proto_s in ("codex", "opencode"):
            for s_key, u_keys in step_units_by_sess.items():
                sess_local_sum = 0.0
                sess_run_fl = 0.0
                sess_in_sum = 0
                sess_out_sum = 0
                for uk_it in u_keys:
                    u_it = step_unit_map[uk_it]
                    act_stream_subs = {
                        rk: sv for rk, sv in u_it.get("req_subs", {}).items() if sv.get("has_stream")
                    }
                    act_term_subs = {
                        rk: sv for rk, sv in u_it.get("term_req_subs", {}).items() if sv.get("has_stream")
                    }
                    term_rids_it = set(u_it.get("term_explicit_rids", set())) | set(act_term_subs)
                    union_rks = set(act_stream_subs) | set(act_term_subs)
                    if u_it["has_term"] and bool(term_rids_it):
                        covered_rks = union_rks & term_rids_it
                        uncovered_stream_rks = set(act_stream_subs) - term_rids_it
                    else:
                        covered_rks = union_rks
                        uncovered_stream_rks = set()
                    extra_disjoint_in = 0
                    extra_disjoint_out = 0
                    extra_disjoint_usd = 0.0
                    for rk_u in uncovered_stream_rks:
                        has_contra = True
                        rsub_u = act_stream_subs[rk_u]
                        extra_disjoint_in += rsub_u["s_in_tok"]
                        extra_disjoint_out += rsub_u["s_out_tok"]
                        rsub_cac_tok = max(0, min(rsub_u["s_in_tok"], rsub_u.get("s_cac_in_tok", 0)))
                        rsub_in_u_fl = rsub_u["s_in_usd"]
                        if rsub_u["s_in_tok"] > 0 and _min_input_usd_per_1m(profile) < float(profile.input_usd_per_1m):
                            rsub_in_u_fl = max(
                                rsub_in_u_fl,
                                estimate_cost_usd(
                                    prof_in_only,
                                    rsub_u["s_in_tok"],
                                    0,
                                    cached_input_tokens=rsub_cac_tok,
                                ),
                            )
                        extra_disjoint_usd += max(
                            rsub_u["s_rec_usd"], rsub_in_u_fl + rsub_u["s_out_usd"]
                        )
                    sub_in_tok = 0
                    sub_out_tok = 0
                    sub_in_usd = 0.0
                    sub_out_usd = 0.0
                    sub_rec_usd = 0.0
                    singleton_cov: dict[Any, tuple[int, int, float, float, float]] = {}
                    sg_unc_in: dict[Any, int] = {}
                    sg_cac_in: dict[Any, int] = {}
                    for rk_c in covered_rks:
                        s_sub_c = act_stream_subs.get(rk_c)
                        t_sub_c = act_term_subs.get(rk_c)
                        c_in_tok = max(
                            s_sub_c["s_in_tok"] if s_sub_c else 0,
                            t_sub_c["s_in_tok"] if t_sub_c else 0,
                        )
                        c_unc_in_tok = max(
                            s_sub_c.get("s_unc_in_tok", 0) if s_sub_c else 0,
                            t_sub_c.get("s_unc_in_tok", 0) if t_sub_c else 0,
                        )
                        c_cac_in_tok = max(
                            s_sub_c.get("s_cac_in_tok", 0) if s_sub_c else 0,
                            t_sub_c.get("s_cac_in_tok", 0) if t_sub_c else 0,
                        )
                        c_out_tok = max(
                            s_sub_c["s_out_tok"] if s_sub_c else 0,
                            t_sub_c["s_out_tok"] if t_sub_c else 0,
                        )
                        c_in_u = max(
                            s_sub_c["s_in_usd"] if s_sub_c else 0.0,
                            t_sub_c["s_in_usd"] if t_sub_c else 0.0,
                        )
                        c_out_u = max(
                            s_sub_c["s_out_usd"] if s_sub_c else 0.0,
                            t_sub_c["s_out_usd"] if t_sub_c else 0.0,
                        )
                        s_tot_u = (
                            max(s_sub_c["s_rec_usd"], s_sub_c["s_in_usd"] + s_sub_c["s_out_usd"])
                            if s_sub_c
                            else 0.0
                        )
                        t_tot_u = (
                            max(t_sub_c["s_rec_usd"], t_sub_c["s_in_usd"] + t_sub_c["s_out_usd"])
                            if t_sub_c
                            else 0.0
                        )
                        c_tot_u = max(s_tot_u, t_tot_u, c_in_u + c_out_u)
                        singleton_cov[rk_c] = (c_in_tok, c_out_tok, c_in_u, c_out_u, c_tot_u)
                        sg_unc_in[rk_c] = c_unc_in_tok
                        sg_cac_in[rk_c] = c_cac_in_tok
                        sub_in_tok += c_in_tok
                        sub_out_tok += c_out_tok
                        sub_in_usd += c_in_u
                        sub_out_usd += c_out_u
                        sub_rec_usd += c_tot_u
                    raw_bundle_subs = {
                        bk: bv
                        for bk, bv in u_it.get("term_bundle_subs", {}).items()
                        if bv.get("has_stream")
                    }
                    excess_bundles: list[tuple[frozenset[str], int, int, float, float, float, int, int]] = []
                    for bk_s, bv_s in raw_bundle_subs.items():
                        b_tot_u = max(bv_s["s_rec_usd"], bv_s["s_in_usd"] + bv_s["s_out_usd"])
                        sg_in = sum(singleton_cov[rk][0] for rk in bk_s if rk in singleton_cov)
                        sg_unc = sum(sg_unc_in[rk] for rk in bk_s if rk in sg_unc_in)
                        sg_cac = sum(sg_cac_in[rk] for rk in bk_s if rk in sg_cac_in)
                        sg_out = sum(singleton_cov[rk][1] for rk in bk_s if rk in singleton_cov)
                        sg_in_u = sum(singleton_cov[rk][2] for rk in bk_s if rk in singleton_cov)
                        sg_out_u = sum(singleton_cov[rk][3] for rk in bk_s if rk in singleton_cov)
                        sg_tot_u = sum(singleton_cov[rk][4] for rk in bk_s if rk in singleton_cov)
                        b_eff_in_u = max(bv_s["s_in_usd"], sg_in_u)
                        b_eff_out_u = max(bv_s["s_out_usd"], sg_out_u)
                        b_eff_tot_u = max(b_tot_u, sg_tot_u, b_eff_in_u + b_eff_out_u)
                        if (
                            bv_s["s_in_tok"] > sg_in
                            or bv_s.get("s_unc_in_tok", 0) > sg_unc
                            or bv_s.get("s_cac_in_tok", 0) > sg_cac
                            or bv_s["s_out_tok"] > sg_out
                            or b_eff_in_u > sg_in_u + 1e-12
                            or b_eff_out_u > sg_out_u + 1e-12
                            or b_eff_tot_u > sg_tot_u + 1e-12
                        ):
                            excess_bundles.append(
                                (
                                    bk_s,
                                    max(bv_s["s_in_tok"], sg_in),
                                    max(bv_s["s_out_tok"], sg_out),
                                    b_eff_in_u,
                                    b_eff_out_u,
                                    b_eff_tot_u,
                                    max(bv_s.get("s_unc_in_tok", 0), sg_unc),
                                    max(bv_s.get("s_cac_in_tok", 0), sg_cac),
                                )
                            )
                    def _solve_hyperedge_component_mwis(
                        edge_sets: list[frozenset[Any]],
                        comp_idxs: list[int],
                        weight_fn: Callable[[int], float],
                        *,
                        eps_w: float,
                        int_ceil_each: bool = False,
                        _already_active_connected: bool = False,
                    ) -> tuple[bool, float, float, list[int]]:
                        act_pairs = [
                            (gi, float(weight_fn(gi)))
                            for gi in comp_idxs
                            if float(weight_fn(gi)) > eps_w
                        ]
                        if not act_pairs:
                            return True, 0.0, 0.0, []
                        if len(act_pairs) == 1:
                            gi0, w0 = act_pairs[0]
                            w0_out = float(math.ceil(w0 - 1e-9)) if int_ceil_each else w0
                            return True, w0_out, w0_out, [gi0]
                        if not _already_active_connected:
                            act_v_to_pos: dict[Any, list[int]] = {}
                            for pos_a, (gi_a, _wa) in enumerate(act_pairs):
                                for v_a in edge_sets[gi_a]:
                                    act_v_to_pos.setdefault(v_a, []).append(pos_a)
                            vis_a = [False] * len(act_pairs)
                            act_subcomps: list[list[int]] = []
                            for p0 in range(len(act_pairs)):
                                if vis_a[p0]:
                                    continue
                                vis_a[p0] = True
                                st_a = [p0]
                                sub_gis: list[int] = []
                                while st_a:
                                    pa = st_a.pop()
                                    gi_pa = act_pairs[pa][0]
                                    sub_gis.append(gi_pa)
                                    for va in edge_sets[gi_pa]:
                                        for nb_pa in act_v_to_pos.get(va, ()):
                                            if not vis_a[nb_pa]:
                                                vis_a[nb_pa] = True
                                                st_a.append(nb_pa)
                                act_subcomps.append(sub_gis)
                            if len(act_subcomps) > 1:
                                all_ok = True
                                sum_lb = 0.0
                                sum_ub = 0.0
                                all_chosen: list[int] = []
                                for sub_gis in act_subcomps:
                                    s_ok, s_lb, s_ub, s_ch = _solve_hyperedge_component_mwis(
                                        edge_sets,
                                        sub_gis,
                                        weight_fn,
                                        eps_w=eps_w,
                                        int_ceil_each=int_ceil_each,
                                        _already_active_connected=True,
                                    )
                                    if not s_ok:
                                        all_ok = False
                                    sum_lb += s_lb
                                    sum_ub += s_ub
                                    all_chosen.extend(s_ch)
                                return all_ok, sum_lb, max(sum_lb, sum_ub), all_chosen
                        act_pairs.sort(
                            key=lambda p: (-p[1], tuple(sorted(edge_sets[p[0]], key=repr)))
                        )
                        m_c = len(act_pairs)
                        g_idxs = [p[0] for p in act_pairs]
                        w_arr = [p[1] for p in act_pairs]
                        r_sets = [edge_sets[gi] for gi in g_idxs]
                        rk_mask_map: dict[Any, int] = {}
                        for i_c, ri in enumerate(r_sets):
                            bit_i = 1 << i_c
                            for rk_i in ri:
                                rk_mask_map[rk_i] = rk_mask_map.get(rk_i, 0) | bit_i
                        conf_masks = [0] * m_c
                        for i_c, ri in enumerate(r_sets):
                            msk_i = 1 << i_c
                            for rk_i in ri:
                                msk_i |= rk_mask_map[rk_i]
                            conf_masks[i_c] = msk_i

                        best_g = 0.0
                        best_m = 0
                        for order_c in (
                            list(range(m_c)),
                            sorted(
                                range(m_c),
                                key=lambda idx_o: -w_arr[idx_o] / max(1, conf_masks[idx_o].bit_count()),
                            ),
                        ):
                            gm = 0
                            gg = 0.0
                            blk = 0
                            for idx_o in order_c:
                                bit_o = 1 << idx_o
                                if not (blk & bit_o):
                                    gm |= bit_o
                                    gg += w_arr[idx_o]
                                    blk |= conf_masks[idx_o]
                            if gg > best_g + eps_w:
                                best_g = gg
                                best_m = gm

                        max_nodes = 25000
                        nodes_seen = 0
                        aborted = False

                        def _sum_mask_weights(msk: int) -> float:
                            tot_w = 0.0
                            tmp = msk
                            while tmp:
                                lb = tmp & -tmp
                                tot_w += w_arr[lb.bit_length() - 1]
                                tmp ^= lb
                            return tot_w

                        def _is_induced_clique(n_msk: int) -> bool:
                            if n_msk.bit_count() <= 2:
                                return True
                            tmp_n = n_msk
                            while tmp_n:
                                lb_n = tmp_n & -tmp_n
                                if (n_msk & conf_masks[lb_n.bit_length() - 1]) != n_msk:
                                    return False
                                tmp_n ^= lb_n
                            return True

                        def _reduce_dominating_deg01(
                            avail: int, cur_g: float, cur_m: int
                        ) -> tuple[int, float, int]:
                            q_cand: list[int] = []
                            tmp_init = avail
                            while tmp_init:
                                lb_q = tmp_init & -tmp_init
                                idx_q = lb_q.bit_length() - 1
                                tmp_init ^= lb_q
                                if (avail & conf_masks[idx_q]).bit_count() <= 2:
                                    q_cand.append(idx_q)
                            while q_cand and avail:
                                v_q = q_cand.pop()
                                bit_vq = 1 << v_q
                                if not (avail & bit_vq):
                                    continue
                                nb_vq = avail & conf_masks[v_q]
                                deg_c = nb_vq.bit_count()
                                if deg_c == 1:
                                    cur_m |= bit_vq
                                    cur_g += w_arr[v_q]
                                    avail ^= bit_vq
                                elif deg_c == 2:
                                    other_bit = nb_vq ^ bit_vq
                                    u_q = other_bit.bit_length() - 1
                                    if w_arr[v_q] + eps_w >= w_arr[u_q]:
                                        u_nbs = (avail & conf_masks[u_q]) & ~nb_vq
                                        cur_m |= bit_vq
                                        cur_g += w_arr[v_q]
                                        avail &= ~nb_vq
                                        while u_nbs:
                                            lb_z = u_nbs & -u_nbs
                                            z_q = lb_z.bit_length() - 1
                                            u_nbs ^= lb_z
                                            if (avail & conf_masks[z_q]).bit_count() <= 2:
                                                q_cand.append(z_q)
                            return avail, cur_g, cur_m

                        init_av, init_g, init_m = _reduce_dominating_deg01((1 << m_c) - 1, 0.0, 0)
                        bnb_stack: list[tuple[int, float, int]] = [(init_av, init_g, init_m)]
                        while bnb_stack and not aborted:
                            avail, cur_g, cur_m = bnb_stack.pop()
                            pruned_frame = False
                            while avail:
                                if cur_g + _sum_mask_weights(avail) <= best_g + eps_w:
                                    pruned_frame = True
                                    break
                                progressed = False
                                first_lb = avail & -avail
                                first_i = first_lb.bit_length() - 1
                                first_nb = avail & conf_masks[first_i]
                                if _is_induced_clique(first_nb):
                                    removed_nb = first_nb
                                    cur_m |= first_lb
                                    cur_g += w_arr[first_i]
                                    avail &= ~removed_nb
                                    continue
                                av_next, cur_g, cur_m = _reduce_dominating_deg01(avail, cur_g, cur_m)
                                if av_next != avail:
                                    avail = av_next
                                    progressed = True
                                if not progressed:
                                    break
                            if pruned_frame:
                                continue
                            if not avail:
                                if cur_g > best_g + eps_w:
                                    best_g = cur_g
                                    best_m = cur_m
                                continue
                            if cur_g + _sum_mask_weights(avail) <= best_g + eps_w:
                                continue
                            nodes_seen += 1
                            if nodes_seen > max_nodes:
                                aborted = True
                                break
                            piv_lb = avail & -avail
                            piv_i = piv_lb.bit_length() - 1
                            bnb_stack.append((avail ^ piv_lb, cur_g, cur_m))
                            bnb_stack.append((avail & ~conf_masks[piv_i], cur_g + w_arr[piv_i], cur_m | piv_lb))
                        chosen_global: list[int] = []
                        tm = best_m
                        while tm:
                            lb = tm & -tm
                            chosen_global.append(g_idxs[lb.bit_length() - 1])
                            tm ^= lb

                        # Fractional Hyperedge Packing LP (`max w^T y s.t. A y <= 1, y >= 0`) for cyclic overlaps (`R105-P1-01`):
                        v_map: dict[Any, int] = {}
                        e_vlists: list[list[int]] = []
                        inc_edge_count = 0
                        for ri in r_sets:
                            vl: list[int] = []
                            for v_x in ri:
                                vid = v_map.get(v_x)
                                if vid is None:
                                    vid = len(v_map)
                                    v_map[v_x] = vid
                                vl.append(vid)
                            e_vlists.append(vl)
                            inc_edge_count += len(vl)
                        n_v = len(v_map)
                        v_inc: list[list[int]] = [[] for _ in range(n_v)]
                        for j_e, vl in enumerate(e_vlists):
                            for vid in vl:
                                v_inc[vid].append(j_e)

                        # Check if bipartite vertex-hyperedge incidence graph is acyclic (forest -> Totally Unimodular!)
                        # Weight filtering (`weight_fn(gi) > eps_w`) can split a component into multiple incidence components (`R106-P2-01`):
                        vis_v = [False] * n_v
                        vis_he = [False] * m_c
                        inc_cc = 0
                        for j0 in range(m_c):
                            if vis_he[j0]:
                                continue
                            inc_cc += 1
                            vis_he[j0] = True
                            st_he = [j0]
                            while st_he:
                                je_cur = st_he.pop()
                                for vid_cur in e_vlists[je_cur]:
                                    if not vis_v[vid_cur]:
                                        vis_v[vid_cur] = True
                                        for nb_je in v_inc[vid_cur]:
                                            if not vis_he[nb_je]:
                                                vis_he[nb_je] = True
                                                st_he.append(nb_je)
                        inc_is_forest = all(len(vl) > 0 for vl in e_vlists) and (
                            inc_edge_count == (n_v + m_c - inc_cc)
                        )
                        single_hub = any(len(elist) == m_c for elist in v_inc)

                        frac_lb = best_g
                        frac_ub: float | None = best_g if (not aborted and (inc_is_forest or single_hub)) else None

                        if frac_ub is None and m_c <= 96 and n_v > 0:
                            # Exact Primal Simplex from feasible origin y = 0, slack s = 1:
                            n_cols = m_c + n_v
                            rhs_c = n_cols
                            tab: list[list[float]] = []
                            for r_v in range(n_v):
                                row_v = [0.0] * (n_cols + 1)
                                for j_inc in v_inc[r_v]:
                                    row_v[j_inc] = 1.0
                                row_v[m_c + r_v] = 1.0
                                row_v[rhs_c] = 1.0
                                tab.append(row_v)
                            obj_row = [0.0] * (n_cols + 1)
                            for j_e in range(m_c):
                                obj_row[j_e] = -w_arr[j_e]
                            tab.append(obj_row)
                            basis = [m_c + r_v for r_v in range(n_v)]
                            lp_opt = False
                            for piv_step in range(600):
                                use_bland = piv_step >= 80
                                enter_c = -1
                                best_rc = -1e-11
                                for c_idx in range(n_cols):
                                    rc = tab[n_v][c_idx]
                                    if rc < -1e-11:
                                        if use_bland:
                                            enter_c = c_idx
                                            break
                                        if rc < best_rc:
                                            best_rc = rc
                                            enter_c = c_idx
                                if enter_c < 0:
                                    lp_opt = True
                                    break
                                piv_r = -1
                                best_ratio = math.inf
                                best_bvar = n_cols + 1
                                for r_v in range(n_v):
                                    a_rc = tab[r_v][enter_c]
                                    if a_rc > 1e-11:
                                        ratio = tab[r_v][rhs_c] / a_rc
                                        if ratio < best_ratio - 1e-13 or (
                                            abs(ratio - best_ratio) <= 1e-13 and basis[r_v] < best_bvar
                                        ):
                                            best_ratio = ratio
                                            best_bvar = basis[r_v]
                                            piv_r = r_v
                                if piv_r < 0:
                                    break
                                piv_val = tab[piv_r][enter_c]
                                inv_piv = 1.0 / piv_val
                                piv_row_ref = tab[piv_r]
                                for c_idx in range(n_cols + 1):
                                    piv_row_ref[c_idx] *= inv_piv
                                piv_row_ref[enter_c] = 1.0
                                for r_other in range(n_v + 1):
                                    if r_other == piv_r:
                                        continue
                                    f_o = tab[r_other][enter_c]
                                    if abs(f_o) > 1e-15:
                                        o_ref = tab[r_other]
                                        for c_idx in range(n_cols + 1):
                                            o_ref[c_idx] -= f_o * piv_row_ref[c_idx]
                                        o_ref[enter_c] = 0.0
                                basis[piv_r] = enter_c

                            y_sol = [0.0] * m_c
                            for r_v in range(n_v):
                                b_idx = basis[r_v]
                                if b_idx < m_c:
                                    y_sol[b_idx] = max(0.0, tab[r_v][rhs_c])
                            max_load = max(
                                (sum(y_sol[j_inc] for j_inc in v_inc[r_v]) for r_v in range(n_v)),
                                default=0.0,
                            )
                            if max_load > 1.0:
                                y_sol = [yv / max_load for yv in y_sol]
                            lp_lb = sum(w_arr[j_e] * y_sol[j_e] for j_e in range(m_c))
                            if lp_lb > frac_lb:
                                frac_lb = lp_lb
                            if lp_opt:
                                u_dual = [max(0.0, tab[n_v][m_c + r_v]) for r_v in range(n_v)]
                                min_cov_ratio = 1.0
                                for j_e in range(m_c):
                                    if w_arr[j_e] > 0.0:
                                        cov_j = sum(u_dual[vid] for vid in e_vlists[j_e])
                                        if cov_j < w_arr[j_e]:
                                            r_cov = cov_j / w_arr[j_e]
                                            if r_cov < min_cov_ratio:
                                                min_cov_ratio = r_cov
                                if 1e-12 < min_cov_ratio < 1.0:
                                    u_dual = [uv / min_cov_ratio for uv in u_dual]
                                    frac_ub = max(frac_lb, sum(u_dual))
                                elif min_cov_ratio >= 1.0:
                                    frac_ub = max(frac_lb, sum(u_dual))

                        if frac_ub is None and n_v > 0:
                            # Fast simultaneous water-filling fractional packing for large cyclic hypergraphs (>96 edges):
                            y_wf = [0.0] * m_c
                            rem_v = [1.0] * n_v
                            act_e = [j_e for j_e in range(m_c) if e_vlists[j_e]]
                            for _wf_it in range(16):
                                act_e = [
                                    j_e for j_e in act_e if all(rem_v[vid] > 1e-12 for vid in e_vlists[j_e])
                                ]
                                if not act_e:
                                    break
                                deg_act = [0] * n_v
                                for j_e in act_e:
                                    for vid in e_vlists[j_e]:
                                        deg_act[vid] += 1
                                step_wf = min(
                                    rem_v[vid] / deg_act[vid]
                                    for vid in range(n_v)
                                    if deg_act[vid] > 0
                                )
                                if step_wf <= 1e-12:
                                    break
                                for j_e in act_e:
                                    y_wf[j_e] += step_wf
                                    for vid in e_vlists[j_e]:
                                        rem_v[vid] = max(0.0, rem_v[vid] - step_wf)
                            max_wf_load = max(
                                (sum(y_wf[j_inc] for j_inc in v_inc[r_v]) for r_v in range(n_v)),
                                default=0.0,
                            )
                            if max_wf_load > 1.0:
                                y_wf = [yv / max_wf_load for yv in y_wf]
                            wf_lb = sum(w_arr[j_e] * y_wf[j_e] for j_e in range(m_c))
                            if wf_lb > frac_lb:
                                frac_lb = wf_lb
                            # Certify equality if uniform degree cover closes duality gap (e.g. equal-weight large odd cycle):
                            u_cand = [
                                max((w_arr[j_inc] / max(1, len(e_vlists[j_inc])) for j_inc in v_inc[r_v]), default=0.0)
                                for r_v in range(n_v)
                            ]
                            if all(
                                sum(u_cand[vid] for vid in e_vlists[j_e]) + 1e-12 >= w_arr[j_e]
                                for j_e in range(m_c)
                            ):
                                cand_ub = sum(u_cand)
                                if cand_ub <= frac_lb + max(eps_w, 1e-9):
                                    frac_ub = max(frac_lb, cand_ub)

                        is_exact = (frac_ub is not None) and (frac_ub <= frac_lb + max(eps_w, 1e-9))
                        ub_g = frac_ub if frac_ub is not None else sum(w_arr)
                        if int_ceil_each:
                            c_lb = float(math.ceil(frac_lb - 1e-9))
                            c_ub = float(math.ceil(max(frac_lb, ub_g) - 1e-9))
                            return is_exact, c_lb, max(c_lb, c_ub), chosen_global
                        return is_exact, frac_lb, max(frac_lb, ub_g), chosen_global

                    def _partition_hyperedge_components(edge_sets: list[frozenset[Any]]) -> list[list[int]]:
                        n_es = len(edge_sets)
                        v_to_eidxs: dict[Any, list[int]] = {}
                        for idx_e, es in enumerate(edge_sets):
                            for v_e in es:
                                v_to_eidxs.setdefault(v_e, []).append(idx_e)
                        vis_e = [False] * n_es
                        comps_e: list[list[int]] = []
                        for start_e in range(n_es):
                            if vis_e[start_e]:
                                continue
                            vis_e[start_e] = True
                            q_e = [start_e]
                            cur_e_comp: list[int] = []
                            while q_e:
                                ce = q_e.pop()
                                cur_e_comp.append(ce)
                                for ve in edge_sets[ce]:
                                    for nb_e in v_to_eidxs.get(ve, ()):
                                        if not vis_e[nb_e]:
                                            vis_e[nb_e] = True
                                            q_e.append(nb_e)
                            comps_e.append(cur_e_comp)
                        return comps_e

                    base_sg_in_u = sub_in_usd
                    base_sg_out_u = sub_out_usd
                    any_inexact_comp = False
                    comp_ub_extra_usd = 0.0
                    ub_in_u_extra = 0.0
                    ub_out_u_extra = 0.0
                    split_ub_extra_usd = 0.0

                    def _price_certified_int_out_tokens(out_tok: int) -> float:
                        if out_tok <= 0 or profile.output_usd_per_1m <= 0.0:
                            return 0.0
                        if u_it["has_term"] and u_it["t_has_tok"] and out_tok <= u_it["t_out_tok"]:
                            return estimate_cost_usd(prof_out_only, 0, out_tok)
                        return (_clamp_nonneg_tok_int(out_tok) / 1_000_000.0) * float(profile.output_usd_per_1m)

                    def _price_certified_int_in_tokens(in_tok: int, unc_in_tok: int, cac_in_tok: int) -> float:
                        eff_t = max(in_tok, unc_in_tok, cac_in_tok)
                        if eff_t <= 0:
                            return 0.0
                        in_r = float(profile.input_usd_per_1m)
                        cac_r = (
                            float(profile.cached_input_usd_per_1m)
                            if (
                                profile.cached_input_usd_per_1m is not None
                                and math.isfinite(profile.cached_input_usd_per_1m)
                                and profile.cached_input_usd_per_1m >= 0.0
                            )
                            else in_r
                        )
                        if cac_r <= in_r:
                            unc = max(0, min(eff_t, unc_in_tok))
                            cac = eff_t - unc
                        else:
                            cac = max(0, min(eff_t, cac_in_tok))
                            unc = eff_t - cac
                        if u_it["has_term"] and u_it["t_has_tok"] and eff_t <= u_it["t_in_tok"]:
                            return estimate_cost_usd(prof_in_only, eff_t, 0, cached_input_tokens=cac)
                        return (
                            (_clamp_nonneg_tok_int(unc) / 1_000_000.0) * in_r
                            + (_clamp_nonneg_tok_int(cac) / 1_000_000.0) * cac_r
                        )

                    base_sg_unc_in = sum(sg_unc_in.values())
                    base_sg_cac_in = sum(sg_cac_in.values())
                    sub_unc_in_tok = base_sg_unc_in
                    sub_cac_in_tok = base_sg_cac_in

                    if excess_bundles:
                        excess_bundles.sort(key=lambda x: (-x[5], -x[1], -x[2], tuple(sorted(x[0], key=repr))))
                        eb_sets = [b_eb[0] for b_eb in excess_bundles]
                        eb_components = _partition_hyperedge_components(eb_sets)

                        eb_deltas: list[tuple[int, int, float, float, float, int, int]] = []
                        for b_eb in excess_bundles:
                            bk_eb = b_eb[0]
                            sg_in_eb = sum(singleton_cov[rk][0] for rk in bk_eb if rk in singleton_cov)
                            sg_out_eb = sum(singleton_cov[rk][1] for rk in bk_eb if rk in singleton_cov)
                            sg_in_u_eb = sum(singleton_cov[rk][2] for rk in bk_eb if rk in singleton_cov)
                            sg_out_u_eb = sum(singleton_cov[rk][3] for rk in bk_eb if rk in singleton_cov)
                            sg_tot_eb = sum(singleton_cov[rk][4] for rk in bk_eb if rk in singleton_cov)
                            sg_unc_eb = sum(sg_unc_in[rk] for rk in bk_eb if rk in sg_unc_in)
                            sg_cac_eb = sum(sg_cac_in[rk] for rk in bk_eb if rk in sg_cac_in)
                            b_eff_tot_eb = max(b_eb[5], b_eb[3] + b_eb[4])
                            eb_deltas.append(
                                (
                                    max(0, b_eb[1] - sg_in_eb),
                                    max(0, b_eb[2] - sg_out_eb),
                                    max(0.0, b_eff_tot_eb - sg_tot_eb),
                                    max(0.0, b_eb[3] - sg_in_u_eb),
                                    max(0.0, b_eb[4] - sg_out_u_eb),
                                    max(0, b_eb[6] - sg_unc_eb),
                                    max(0, b_eb[7] - sg_cac_eb),
                                )
                            )

                        base_sg_in = sub_in_tok
                        base_sg_out = sub_out_tok
                        gain_in_total = 0
                        gain_unc_in_total = 0
                        gain_cac_in_total = 0
                        gain_out_total = 0
                        gain_in_u_total = 0.0
                        gain_out_u_total = 0.0
                        chosen_usd_bundles: list[tuple[frozenset[str], int, int, float, float, float, int, int]] = []
                        used_usd_rks: set[Any] = set()

                        for comp_c in eb_components:
                            ok_in, g_in_f, _, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: float(eb_deltas[gi][0]), eps_w=0.5, int_ceil_each=True
                            )
                            _ok_unc, g_unc_f, _, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: float(eb_deltas[gi][5]), eps_w=0.5, int_ceil_each=True
                            )
                            _ok_cac, g_cac_f, _, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: float(eb_deltas[gi][6]), eps_w=0.5, int_ceil_each=True
                            )
                            ok_out, g_out_f, _, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: float(eb_deltas[gi][1]), eps_w=0.5, int_ceil_each=True
                            )
                            ok_in_u, g_in_u_f, ub_in_u_f, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: eb_deltas[gi][3], eps_w=1e-12
                            )
                            ok_out_u, g_out_u_f, ub_out_u_f, _ = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: eb_deltas[gi][4], eps_w=1e-12
                            )
                            ok_u, g_u_f, ub_u_f, chosen_u_idxs = _solve_hyperedge_component_mwis(
                                eb_sets, comp_c, lambda gi: eb_deltas[gi][2], eps_w=1e-12
                            )
                            gain_in_c = int(math.ceil(g_in_f - 1e-9))
                            gain_unc_c = int(math.ceil(g_unc_f - 1e-9))
                            gain_cac_c = int(math.ceil(g_cac_f - 1e-9))
                            gain_out_c = int(math.ceil(g_out_f - 1e-9))
                            gain_in_total += gain_in_c
                            gain_unc_in_total += gain_unc_c
                            gain_cac_in_total += gain_cac_c
                            gain_out_total += gain_out_c
                            comp_rks_eb = {rk for gi in comp_c for rk in eb_sets[gi]}
                            comp_sg_in = sum(singleton_cov[rk][0] for rk in comp_rks_eb if rk in singleton_cov)
                            comp_sg_unc = sum(sg_unc_in[rk] for rk in comp_rks_eb if rk in sg_unc_in)
                            comp_sg_cac = sum(sg_cac_in[rk] for rk in comp_rks_eb if rk in sg_cac_in)
                            comp_sg_in_u = sum(singleton_cov[rk][2] for rk in comp_rks_eb if rk in singleton_cov)
                            comp_sg_out = sum(singleton_cov[rk][1] for rk in comp_rks_eb if rk in singleton_cov)
                            comp_sg_out_u = sum(singleton_cov[rk][3] for rk in comp_rks_eb if rk in singleton_cov)
                            comp_int_in_u_gain = max(
                                0.0,
                                _price_certified_int_in_tokens(
                                    comp_sg_in + gain_in_c,
                                    comp_sg_unc + gain_unc_c,
                                    comp_sg_cac + gain_cac_c,
                                )
                                - comp_sg_in_u,
                            )
                            comp_int_out_u_gain = max(
                                0.0,
                                _price_certified_int_out_tokens(comp_sg_out + gain_out_c) - comp_sg_out_u,
                            )
                            gain_in_u_total += max(g_in_u_f, comp_int_in_u_gain)
                            gain_out_u_total += max(g_out_u_f, comp_int_out_u_gain)
                            if not (ok_in and ok_out and ok_in_u and ok_out_u and ok_u):
                                any_inexact_comp = True
                            if not ok_u and ub_u_f > g_u_f + 1e-12:
                                comp_ub_extra_usd += ub_u_f - g_u_f
                            if not ok_in_u and ub_in_u_f > g_in_u_f + 1e-12:
                                ub_in_u_extra += ub_in_u_f - g_in_u_f
                            if not ok_out_u and ub_out_u_f > g_out_u_f + 1e-12:
                                ub_out_u_extra += ub_out_u_f - g_out_u_f
                            for gi_ch in chosen_u_idxs:
                                b_ch = excess_bundles[gi_ch]
                                chosen_usd_bundles.append(b_ch)
                                used_usd_rks.update(b_ch[0])

                        sub_unc_in_tok = base_sg_unc_in + gain_unc_in_total
                        sub_cac_in_tok = base_sg_cac_in + gain_cac_in_total
                        sub_in_tok = max(sub_in_tok, base_sg_in + gain_in_total, sub_unc_in_tok, sub_cac_in_tok)
                        sub_out_tok = max(sub_out_tok, base_sg_out + gain_out_total)
                        sub_in_usd = max(
                            sub_in_usd,
                            base_sg_in_u + gain_in_u_total,
                            _price_certified_int_in_tokens(sub_in_tok, sub_unc_in_tok, sub_cac_in_tok),
                        )
                        sub_out_usd = max(
                            sub_out_usd,
                            base_sg_out_u + gain_out_u_total,
                            _price_certified_int_out_tokens(sub_out_tok),
                        )
                        if chosen_usd_bundles:
                            rem_usd_rks = [rk for rk in singleton_cov if rk not in used_usd_rks]
                            p_in_u = sum(b[3] for b in chosen_usd_bundles) + sum(
                                singleton_cov[rk][2] for rk in rem_usd_rks
                            )
                            p_out_u = sum(b[4] for b in chosen_usd_bundles) + sum(
                                singleton_cov[rk][3] for rk in rem_usd_rks
                            )
                            p_tot_u = sum(b[5] for b in chosen_usd_bundles) + sum(
                                singleton_cov[rk][4] for rk in rem_usd_rks
                            )
                            sub_in_usd = max(sub_in_usd, p_in_u)
                            sub_out_usd = max(sub_out_usd, p_out_u)
                            sub_rec_usd = max(sub_rec_usd, p_tot_u, p_in_u + p_out_u)
                        sub_rec_usd = max(sub_rec_usd, sub_in_usd + sub_out_usd)

                    if raw_bundle_subs:
                        split_edge_map: dict[frozenset[Any], float] = {}
                        split_in_tok_map: dict[frozenset[Any], int] = {}
                        split_unc_in_tok_map: dict[frozenset[Any], int] = {}
                        split_cac_in_tok_map: dict[frozenset[Any], int] = {}
                        split_out_tok_map: dict[frozenset[Any], int] = {}
                        for rk_sp, (_ci_sp, _co_sp, c_in_u_sp, c_out_u_sp, c_tot_u_sp) in singleton_cov.items():
                            if c_tot_u_sp > c_in_u_sp + c_out_u_sp + 1e-12:
                                hk_sg = frozenset(((rk_sp, "in"), (rk_sp, "out")))
                                delta_sg = c_tot_u_sp - (c_in_u_sp + c_out_u_sp)
                                if delta_sg > split_edge_map.get(hk_sg, 0.0):
                                    split_edge_map[hk_sg] = delta_sg
                        for bk_sp, bv_sp in raw_bundle_subs.items():
                            sg_in_tok_sp = sum(singleton_cov[rk][0] for rk in bk_sp if rk in singleton_cov)
                            sg_unc_tok_sp = sum(sg_unc_in[rk] for rk in bk_sp if rk in sg_unc_in)
                            sg_cac_tok_sp = sum(sg_cac_in[rk] for rk in bk_sp if rk in sg_cac_in)
                            sg_out_tok_sp = sum(singleton_cov[rk][1] for rk in bk_sp if rk in singleton_cov)
                            sg_in_u_sp = sum(singleton_cov[rk][2] for rk in bk_sp if rk in singleton_cov)
                            sg_out_u_sp = sum(singleton_cov[rk][3] for rk in bk_sp if rk in singleton_cov)
                            sg_both_u_sp = sg_in_u_sp + sg_out_u_sp
                            b_eff_in_tok_sp = max(bv_sp["s_in_tok"], sg_in_tok_sp)
                            b_eff_unc_sp = max(bv_sp.get("s_unc_in_tok", 0), sg_unc_tok_sp)
                            b_eff_cac_sp = max(bv_sp.get("s_cac_in_tok", 0), sg_cac_tok_sp)
                            b_eff_out_tok_sp = max(bv_sp["s_out_tok"], sg_out_tok_sp)
                            b_eff_in_sp = max(bv_sp["s_in_usd"], sg_in_u_sp)
                            b_eff_out_sp = max(bv_sp["s_out_usd"], sg_out_u_sp)
                            b_tot_sp = max(
                                bv_sp["s_rec_usd"],
                                bv_sp["s_in_usd"] + bv_sp["s_out_usd"],
                                b_eff_in_sp + b_eff_out_sp,
                            )
                            if (
                                b_eff_in_sp > sg_in_u_sp + 1e-12
                                or b_eff_in_tok_sp > sg_in_tok_sp
                                or b_eff_unc_sp > sg_unc_tok_sp
                                or b_eff_cac_sp > sg_cac_tok_sp
                            ):
                                hk_in = frozenset((rk, "in") for rk in bk_sp)
                                delta_in = max(0.0, b_eff_in_sp - sg_in_u_sp)
                                if delta_in > split_edge_map.get(hk_in, 0.0):
                                    split_edge_map[hk_in] = delta_in
                                elif hk_in not in split_edge_map:
                                    split_edge_map[hk_in] = 0.0
                                d_in_tok = max(0, b_eff_in_tok_sp - sg_in_tok_sp)
                                if d_in_tok > split_in_tok_map.get(hk_in, 0):
                                    split_in_tok_map[hk_in] = d_in_tok
                                d_unc_tok = max(0, b_eff_unc_sp - sg_unc_tok_sp)
                                if d_unc_tok > split_unc_in_tok_map.get(hk_in, 0):
                                    split_unc_in_tok_map[hk_in] = d_unc_tok
                                d_cac_tok = max(0, b_eff_cac_sp - sg_cac_tok_sp)
                                if d_cac_tok > split_cac_in_tok_map.get(hk_in, 0):
                                    split_cac_in_tok_map[hk_in] = d_cac_tok
                            if b_eff_out_sp > sg_out_u_sp + 1e-12 or b_eff_out_tok_sp > sg_out_tok_sp:
                                hk_out = frozenset((rk, "out") for rk in bk_sp)
                                delta_out = max(0.0, b_eff_out_sp - sg_out_u_sp)
                                if delta_out > split_edge_map.get(hk_out, 0.0):
                                    split_edge_map[hk_out] = delta_out
                                elif hk_out not in split_edge_map:
                                    split_edge_map[hk_out] = 0.0
                                d_out_tok = max(0, b_eff_out_tok_sp - sg_out_tok_sp)
                                if d_out_tok > split_out_tok_map.get(hk_out, 0):
                                    split_out_tok_map[hk_out] = d_out_tok
                            if b_tot_sp > b_eff_in_sp + b_eff_out_sp + 1e-12 and b_tot_sp > sg_both_u_sp + 1e-12:
                                hk_tot = frozenset((rk, dim) for rk in bk_sp for dim in ("in", "out"))
                                delta_tot = b_tot_sp - sg_both_u_sp
                                if delta_tot > split_edge_map.get(hk_tot, 0.0):
                                    split_edge_map[hk_tot] = delta_tot
                        if split_edge_map:
                            split_items = list(split_edge_map.items())
                            split_sets = [it[0] for it in split_items]
                            split_weights = [it[1] for it in split_items]
                            split_gain_usd = 0.0
                            for sp_comp in _partition_hyperedge_components(split_sets):
                                ok_sp, g_sp_f, ub_sp_f, _ = _solve_hyperedge_component_mwis(
                                    split_sets, sp_comp, lambda gi: split_weights[gi], eps_w=1e-12
                                )
                                comp_sp_gain = g_sp_f
                                sp_dims = {dim for gi in sp_comp for (_rk, dim) in split_sets[gi]}
                                sp_rks = {rk for gi in sp_comp for (rk, _dim) in split_sets[gi]}
                                if sp_dims == {"out"}:
                                    _ok_ot, g_sp_ot_f, _, _ = _solve_hyperedge_component_mwis(
                                        split_sets,
                                        sp_comp,
                                        lambda gi: float(split_out_tok_map.get(split_sets[gi], 0)),
                                        eps_w=0.5,
                                        int_ceil_each=True,
                                    )
                                    sp_sg_ot = sum(singleton_cov[rk][1] for rk in sp_rks if rk in singleton_cov)
                                    sp_sg_ou = sum(singleton_cov[rk][3] for rk in sp_rks if rk in singleton_cov)
                                    sp_int_ou = _price_certified_int_out_tokens(
                                        sp_sg_ot + int(math.ceil(g_sp_ot_f - 1e-9))
                                    )
                                    comp_sp_gain = max(comp_sp_gain, max(0.0, sp_int_ou - sp_sg_ou))
                                elif sp_dims == {"in"}:
                                    _ok_it, g_sp_it_f, _, _ = _solve_hyperedge_component_mwis(
                                        split_sets,
                                        sp_comp,
                                        lambda gi: float(split_in_tok_map.get(split_sets[gi], 0)),
                                        eps_w=0.5,
                                        int_ceil_each=True,
                                    )
                                    _ok_ut, g_sp_ut_f, _, _ = _solve_hyperedge_component_mwis(
                                        split_sets,
                                        sp_comp,
                                        lambda gi: float(split_unc_in_tok_map.get(split_sets[gi], 0)),
                                        eps_w=0.5,
                                        int_ceil_each=True,
                                    )
                                    _ok_ct, g_sp_ct_f, _, _ = _solve_hyperedge_component_mwis(
                                        split_sets,
                                        sp_comp,
                                        lambda gi: float(split_cac_in_tok_map.get(split_sets[gi], 0)),
                                        eps_w=0.5,
                                        int_ceil_each=True,
                                    )
                                    sp_sg_it = sum(singleton_cov[rk][0] for rk in sp_rks if rk in singleton_cov)
                                    sp_sg_ut = sum(sg_unc_in[rk] for rk in sp_rks if rk in sg_unc_in)
                                    sp_sg_ct = sum(sg_cac_in[rk] for rk in sp_rks if rk in sg_cac_in)
                                    sp_sg_iu = sum(singleton_cov[rk][2] for rk in sp_rks if rk in singleton_cov)
                                    sp_int_iu = _price_certified_int_in_tokens(
                                        sp_sg_it + int(math.ceil(g_sp_it_f - 1e-9)),
                                        sp_sg_ut + int(math.ceil(g_sp_ut_f - 1e-9)),
                                        sp_sg_ct + int(math.ceil(g_sp_ct_f - 1e-9)),
                                    )
                                    comp_sp_gain = max(comp_sp_gain, max(0.0, sp_int_iu - sp_sg_iu))
                                split_gain_usd += comp_sp_gain
                                if not ok_sp:
                                    any_inexact_comp = True
                                    if ub_sp_f > g_sp_f + 1e-12:
                                        split_ub_extra_usd += ub_sp_f - g_sp_f
                            sub_rec_usd = max(
                                sub_rec_usd,
                                base_sg_in_u + base_sg_out_u + split_gain_usd,
                            )

                    if any_inexact_comp:
                        has_contra = True
                        total_packing_ub_extra_usd += max(
                            comp_ub_extra_usd,
                            ub_in_u_extra + ub_out_u_extra,
                            split_ub_extra_usd,
                        )
                    eff_has_stream = bool(u_it["has_stream"] or bool(covered_rks) or bool(raw_bundle_subs))
                    eff_s_in_tok = max(u_it["s_in_tok"], sub_in_tok)
                    eff_s_unc_in_tok = max(u_it.get("s_unc_in_tok", 0), sub_unc_in_tok)
                    eff_s_cac_in_tok = max(u_it.get("s_cac_in_tok", 0), sub_cac_in_tok)
                    eff_s_out_tok = max(u_it["s_out_tok"], sub_out_tok)
                    eff_s_in_usd = max(u_it["s_in_usd"], sub_in_usd)
                    if eff_s_in_tok > 0 and _min_input_usd_per_1m(profile) < float(profile.input_usd_per_1m):
                        term_cac_cap = (
                            max(
                                0,
                                min(
                                    u_it.get("t_cac_in_tok", 0),
                                    max(0, u_it["t_in_tok"] - u_it.get("t_unc_in_tok", 0)),
                                ),
                            )
                            if u_it["has_term"]
                            else 0
                        )
                        allowed_s_cac = min(
                            max(0, eff_s_in_tok - eff_s_unc_in_tok),
                            max(eff_s_cac_in_tok, term_cac_cap),
                        )
                        certified_s_unc = max(0, eff_s_in_tok - allowed_s_cac)
                        eff_s_in_usd = max(
                            eff_s_in_usd,
                            _price_certified_int_in_tokens(eff_s_in_tok, certified_s_unc, allowed_s_cac),
                        )
                    eff_s_out_usd = max(u_it["s_out_usd"], sub_out_usd)
                    u_stream_usd = max(
                        u_it["s_rec_usd"],
                        u_it["s_in_usd"] + u_it["s_out_usd"],
                        sub_rec_usd,
                        eff_s_in_usd + eff_s_out_usd,
                    )
                    if u_it["has_term"]:
                        if u_it.get("t_nested_contra"):
                            has_contra = True
                        if u_it["t_has_tok"] and (
                            eff_s_in_tok > u_it["t_in_tok"] or eff_s_out_tok > u_it["t_out_tok"]
                        ):
                            has_contra = True
                        if not u_it["has_tc"] and u_stream_usd > u_it["t_local_usd"] + 1e-9:
                            has_contra = True
                    elif eff_has_stream or extra_disjoint_usd > 0.0:
                        has_contra = True

                    u_term_dir_usd = (
                        u_it["t_local_usd"]
                        if u_it["t_has_sc_red"]
                        else max(u_it["t_local_usd"], u_it["t_in_usd"] + u_it["t_out_usd"])
                    )
                    if not eff_has_stream:
                        u_loc_rec = u_term_dir_usd
                    elif not u_it["has_term"]:
                        u_loc_rec = u_stream_usd
                    elif u_it["t_has_sc_red"]:
                        u_loc_rec = max(u_it["t_local_usd"], u_stream_usd)
                    else:
                        u_loc_rec = max(
                            u_term_dir_usd,
                            u_stream_usd,
                            max(u_it["t_in_usd"], eff_s_in_usd) + max(u_it["t_out_usd"], eff_s_out_usd),
                        )
                    u_loc_rec += extra_disjoint_usd
                    sess_in_sum += max(u_it["t_in_tok"], eff_s_in_tok) + extra_disjoint_in
                    sess_out_sum += max(u_it["t_out_tok"], eff_s_out_tok) + extra_disjoint_out
                    if u_it["has_tc"]:
                        u_stream_only = (u_stream_usd if eff_has_stream else 0.0) + extra_disjoint_usd
                        step_inc_fl = max(u_stream_only, u_it["t_explicit_sc_usd"] + extra_disjoint_usd)
                        req_tc_floor = max(
                            sess_run_fl + step_inc_fl,
                            u_stream_only,
                            u_it["t_explicit_usd"] + extra_disjoint_usd,
                        )
                        if u_it["tc_val"] + 1e-9 < req_tc_floor:
                            has_contra = True
                        sess_local_sum += step_inc_fl
                        sess_run_fl = max(req_tc_floor, u_it["tc_val"])
                    else:
                        sess_local_sum += u_loc_rec
                        sess_run_fl += u_loc_rec
                total_rec_in += sess_in_sum
                total_rec_out += sess_out_sum
                total_rec_usd += sess_run_fl
        else:
            for sess_d in other_sessions.values():
                s_in_sum = 0
                s_unc_sum = 0
                s_cac_sum = 0
                s_out_sum = 0
                s_in_u_sum = 0.0
                s_out_u_sum = 0.0
                s_tot_u_sum = 0.0
                any_sub_stream = False
                for sub_it in sess_d["subs"]:
                    if not sub_it["has_stream"]:
                        continue
                    any_sub_stream = True
                    s_in_sum += sub_it["s_in_tok"]
                    s_unc_sum += sub_it.get("s_unc_in_tok", 0)
                    s_cac_sum += sub_it.get("s_cac_in_tok", 0)
                    s_out_sum += sub_it["s_out_tok"]
                    s_in_u_sum += sub_it["s_in_usd"]
                    s_out_u_sum += sub_it["s_out_usd"]
                    s_tot_u_sum += max(sub_it["s_rec_usd"], sub_it["s_in_usd"] + sub_it["s_out_usd"])
                t_u = sess_d["term"]
                if s_in_sum > 0 and _min_input_usd_per_1m(profile) < float(profile.input_usd_per_1m):
                    term_cac_cap_o = (
                        max(
                            0,
                            min(
                                t_u.get("t_cac_in_tok", 0),
                                max(0, t_u["t_in_tok"] - t_u.get("t_unc_in_tok", 0)),
                            ),
                        )
                        if t_u["has_term"]
                        else 0
                    )
                    allowed_o_cac = min(
                        max(0, s_in_sum - s_unc_sum),
                        max(s_cac_sum, term_cac_cap_o),
                    )
                    cert_o_in_u = estimate_cost_usd(prof_in_only, s_in_sum, 0, cached_input_tokens=allowed_o_cac)
                    s_in_u_sum = max(s_in_u_sum, cert_o_in_u)
                    s_tot_u_sum = max(s_tot_u_sum, s_in_u_sum + s_out_u_sum)
                if t_u["has_tc"]:
                    t_eff_usd = max(t_u["tc_val"], t_u["t_explicit_usd"])
                elif t_u["t_has_sc_red"]:
                    t_eff_usd = t_u["t_local_usd"]
                else:
                    t_eff_usd = max(t_u["t_local_usd"], t_u["t_in_usd"] + t_u["t_out_usd"])
                if t_u["has_term"]:
                    if t_u.get("t_nested_contra"):
                        has_contra = True
                    if t_u["t_has_tok"] and (s_in_sum > t_u["t_in_tok"] or s_out_sum > t_u["t_out_tok"]):
                        has_contra = True
                    if any_sub_stream and s_tot_u_sum > t_eff_usd + 1e-9:
                        has_contra = True
                elif any_sub_stream:
                    has_contra = True

                if not any_sub_stream:
                    s_rec_usd = t_eff_usd
                elif not t_u["has_term"]:
                    s_rec_usd = s_tot_u_sum
                elif t_u["has_tc"] or t_u["t_has_sc_red"]:
                    s_rec_usd = max(t_eff_usd, s_tot_u_sum)
                else:
                    s_rec_usd = max(
                        t_eff_usd,
                        s_tot_u_sum,
                        max(t_u["t_in_usd"], s_in_u_sum) + max(t_u["t_out_usd"], s_out_u_sum),
                    )
                total_rec_in += max(t_u["t_in_tok"], s_in_sum)
                total_rec_out += max(t_u["t_out_tok"], s_out_sum)
                total_rec_usd += s_rec_usd

        if _packing_ub_box is not None and total_packing_ub_extra_usd > 0.0:
            _packing_ub_box.append(round(total_rec_usd + total_packing_ub_extra_usd, 12))
        return has_contra, total_rec_in, total_rec_out, round(total_rec_usd, 12)

    def _compute_notice_billing_floor() -> tuple[bool, float, dict[Any, float]]:
        notice_bad = False
        notice_fl = float(decoded.notice_usd_floor or 0.0)
        if not decoded.notice_events and not decoded.billing:
            return False, notice_fl, {}

        _STEP_ID_FIELD_GROUPS: tuple[tuple[str, ...], ...] = (
            ("step_id", "stepID"),
            ("tool_call_id", "toolCallId", "call_id", "callId", "tool_use_id", "toolUseId"),
            ("item_id", "itemId"),
            ("request_id", "requestId"),
            ("turn_id", "turnId"),
            ("id", "event_id", "eventId"),
            ("message_id", "messageID"),
        )
        _INCREMENTAL_STEP_KEY_TAGS: frozenset[str] = frozenset(
            {
                "step_id",
                "tool_call_id",
                "item_id",
                "request_id",
                "list_slot",
                "anon_list_slot",
                "dup_sibling_slot",
            }
        )

        def _coerce_step_id_scalar(fv: Any) -> str | None:
            if isinstance(fv, str) and fv.strip():
                return fv.strip()
            if type(fv) is int:
                return str(fv)
            return None

        def _extract_local_step_key(nd: dict[str, Any]) -> tuple[bool, tuple[str, str] | None]:
            nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
            for grp in _STEP_ID_FIELD_GROUPS:
                canon_tag = grp[0]
                vals: list[str] = []
                saw_invalid = False
                for fk in grp:
                    if isinstance(nd_dups.get(fk), list):
                        for dv in nd_dups[fk]:
                            sv = _coerce_step_id_scalar(dv)
                            if sv is None and dv is not None:
                                saw_invalid = True
                            elif sv is not None:
                                vals.append(sv)
                    elif fk in nd:
                        rv = nd.get(fk)
                        sv = _coerce_step_id_scalar(rv)
                        if sv is None and rv is not None:
                            saw_invalid = True
                        elif sv is not None:
                            vals.append(sv)
                if saw_invalid or len(set(vals)) > 1:
                    return False, None
                if vals:
                    return True, (canon_tag, vals[0])
            return True, None

        def _find_unique_descendant_step_key(
            nd: dict[str, Any], depth_d: int = 0
        ) -> tuple[str, str] | None:
            if not isinstance(nd, dict) or depth_d > 16:
                return None
            found_keys: set[tuple[str, str]] = set()
            invalid_seen = False

            def _scan_desc(cur: dict[str, Any], d: int) -> None:
                nonlocal invalid_seen
                if d > 16 or invalid_seen or len(found_keys) > 1:
                    return
                if d > 0:
                    ok_k, k_loc = _extract_local_step_key(cur)
                    if not ok_k:
                        invalid_seen = True
                        return
                    if k_loc is not None:
                        found_keys.add(k_loc)
                        return
                c_dups = cur.get("_json_dup_keys") if isinstance(cur.get("_json_dup_keys"), dict) else {}
                for sk in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS:
                    raw_subs: list[Any] = []
                    if isinstance(c_dups.get(sk), list):
                        raw_subs.extend(c_dups[sk])
                    elif sk in cur:
                        raw_subs.append(cur.get(sk))
                    for raw_sub in raw_subs:
                        if not isinstance(raw_sub, (dict, list)):
                            continue
                        sub_dicts, _ = cli_events._iter_nested_container_dicts(raw_sub)
                        for sd in sub_dicts:
                            _scan_desc(sd, d + 1)

            _scan_desc(nd, 0)
            if not invalid_seen and len(found_keys) == 1:
                return next(iter(found_keys))
            return None

        _FINE_STEP_TAGS = ("step_id", "tool_call_id", "item_id")
        _DIRECT_COST_FIELDS = (
            "step_cost_usd",
            "cost",
            "total_cost_usd",
            "cost_usd",
            "costUSD",
            "modelUsage",
            "model_usage",
            "usage",
            "tokens",
        )

        def _node_has_direct_cost_fields(nd_c: dict[str, Any]) -> bool:
            dd = nd_c.get("_json_dup_keys") if isinstance(nd_c.get("_json_dup_keys"), dict) else {}
            return any(fk in nd_c or fk in dd for fk in _DIRECT_COST_FIELDS)

        def _resolve_wrapper_identity(
            nd_w: dict[str, Any], base_sess: Any, depth_w: int
        ) -> tuple[bool, Any, tuple[str, str] | None]:
            """Resolve (ok, effective_session, step_key) through transparent single-child wrappers."""
            cur_w = nd_w
            sess_w = base_sess
            for _hop in range(16):
                if not isinstance(cur_w, dict) or depth_w + _hop > 16:
                    return False, sess_w, None
                ok_s, s_v = _extract_local_session_override(cur_w)
                if not ok_s:
                    return False, sess_w, None
                if s_v is not None:
                    sess_w = s_v
                ok_k, k_v = _extract_local_step_key(cur_w)
                if not ok_k:
                    return False, sess_w, None
                if k_v is not None:
                    return True, sess_w, k_v
                if _node_has_direct_cost_fields(cur_w):
                    return True, sess_w, None
                c_dups = cur_w.get("_json_dup_keys") if isinstance(cur_w.get("_json_dup_keys"), dict) else {}
                kids: list[dict[str, Any]] = []
                for sk_w in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS:
                    raw_w = list(c_dups[sk_w]) if isinstance(c_dups.get(sk_w), list) else (
                        [cur_w.get(sk_w)] if sk_w in cur_w else []
                    )
                    for rw in raw_w:
                        if isinstance(rw, (dict, list)):
                            sub_w, _ = cli_events._iter_nested_container_dicts(rw)
                            kids.extend(sub_w)
                if len(kids) != 1:
                    return True, sess_w, None
                cur_w = kids[0]
            return False, sess_w, None

        def _is_pure_coarse_wrapper_over_fine_step(nd_f: dict[str, Any], depth_f: int) -> bool:
            """True when every cost-bearing node under a cost-free coarse sibling is covered by a fine step key."""
            if _node_has_direct_cost_fields(nd_f):
                return False
            fine_keys: set[tuple[str, str]] = set()
            bad_f = False

            def _scan_f(cur_f: dict[str, Any], d_f: int) -> None:
                nonlocal bad_f
                if bad_f:
                    return
                if d_f > 16:
                    bad_f = True
                    return
                if d_f > 0:
                    ok_kf, kf = _extract_local_step_key(cur_f)
                    if not ok_kf:
                        bad_f = True
                        return
                    if kf is not None and kf[0] in _FINE_STEP_TAGS:
                        fine_keys.add(kf)
                        return
                    if _node_has_direct_cost_fields(cur_f):
                        bad_f = True
                        return
                cd_f = cur_f.get("_json_dup_keys") if isinstance(cur_f.get("_json_dup_keys"), dict) else {}
                for sk_f in cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS:
                    raw_f = list(cd_f[sk_f]) if isinstance(cd_f.get(sk_f), list) else (
                        [cur_f.get(sk_f)] if sk_f in cur_f else []
                    )
                    for rf_ in raw_f:
                        if isinstance(rf_, (dict, list)):
                            sub_f, _ = cli_events._iter_nested_container_dicts(rf_)
                            for sdf in sub_f:
                                _scan_f(sdf, d_f + 1)

            _scan_f(nd_f, 0)
            return (not bad_f) and len(fine_keys) >= 1

        def _iter_indexed_container_dicts(
            val: Any, *, max_list_depth: int = 4
        ) -> tuple[list[tuple[str | None, dict[str, Any]]], bool]:
            out_idx: list[tuple[str | None, dict[str, Any]]] = []
            ovf_idx = False

            def _collect_idx(cur: Any, pfx: str | None, ldepth: int) -> None:
                nonlocal ovf_idx
                if isinstance(cur, dict):
                    out_idx.append((pfx, cur))
                elif isinstance(cur, list):
                    if ldepth > max_list_depth:
                        ovf_idx = True
                        return
                    for i_el, el in enumerate(cur):
                        if isinstance(el, (dict, list)):
                            sub_pfx = str(i_el) if pfx is None else f"{pfx}.{i_el}"
                            _collect_idx(el, sub_pfx, ldepth + 1)

            _collect_idx(val, None, 0)
            return out_idx, ovf_idx

        def _extract_local_session_override(nd: dict[str, Any]) -> tuple[bool, str | None]:
            nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}
            vals: list[str] = []
            found_any = False
            for kn in ("session_id", "sessionID", "thread_id"):
                if isinstance(nd_dups.get(kn), list):
                    found_any = True
                    for dv in nd_dups[kn]:
                        if not isinstance(dv, str) or not dv.strip():
                            return False, None
                        vals.append(dv.strip())
                elif kn in nd and nd.get(kn) is not None:
                    found_any = True
                    rv = nd.get(kn)
                    if not isinstance(rv, str) or not rv.strip():
                        return False, None
                    vals.append(rv.strip())
            if not found_any:
                return True, None
            if len(set(vals)) != 1:
                return False, None
            return True, vals[0]

        def _price_mu_probe(mu_probe: dict[str, Any]) -> tuple[float, float]:
            nonlocal notice_bad
            m_found, best_mu, best_mu_step, m_conf = cli_events.price_model_usage_floor(
                mu_probe,
                lambda pm_in, pm_out, pm_cr, pm_cc: estimate_cost_usd(
                    profile,
                    pm_in + pm_cr + pm_cc,
                    pm_out,
                    cached_input_tokens=min(pm_in + pm_cr + pm_cc, pm_cr),
                ),
                recursive=False,
            )
            if m_conf:
                notice_bad = True
            if not m_found:
                return 0.0, 0.0
            return best_mu, best_mu_step

        def _extract_valid_frame_uuid(rec_d: dict[str, Any], *, flag_bad: bool) -> str | None:
            nonlocal notice_bad
            dups_d = rec_d.get("_json_dup_keys") if isinstance(rec_d.get("_json_dup_keys"), dict) else {}
            if isinstance(dups_d.get("uuid"), list):
                u_vals: list[str] = []
                for uv in dups_d["uuid"]:
                    if isinstance(uv, str) and uv.strip():
                        u_vals.append(uv.strip())
                    elif uv is not None:
                        if flag_bad:
                            notice_bad = True
                        return None
                if len(set(u_vals)) > 1:
                    if flag_bad:
                        notice_bad = True
                    return None
                return u_vals[0] if u_vals else None
            if "uuid" in rec_d and rec_d.get("uuid") is not None:
                uv_s = rec_d.get("uuid")
                if isinstance(uv_s, str) and uv_s.strip():
                    return uv_s.strip()
                if flag_bad:
                    notice_bad = True
            return None

        direct_step_max_by_sess: dict[Any, dict[tuple[Any, ...], float]] = {}
        cum_notice_floor_by_sess: dict[Any, float] = {}
        amb_notice_sess: Any = None
        bad_notice_sess_idx = 0
        bad_notice_step_idx = 0
        notice_frame_idx = 0

        def _record_cum_sess(sess_k: Any, val_u: float) -> None:
            nonlocal notice_fl
            if val_u > notice_fl:
                notice_fl = val_u
            if val_u > cum_notice_floor_by_sess.get(sess_k, 0.0):
                cum_notice_floor_by_sess[sess_k] = val_u

        def _record_step_trie_entry(sess_k: Any, chain_k: tuple[Any, ...], val_u: float) -> None:
            if val_u <= 0.0 or not chain_k:
                return
            s_map = direct_step_max_by_sess.setdefault(sess_k, {})
            if val_u > s_map.get(chain_k, 0.0):
                s_map[chain_k] = val_u

        def _eval_session_step_trie(s_map: dict[tuple[Any, ...], float]) -> float:
            if not s_map:
                return 0.0
            children_by_parent: dict[tuple[Any, ...], set[tuple[Any, ...]]] = {}
            for ch in s_map:
                for plen in range(len(ch)):
                    children_by_parent.setdefault(ch[:plen], set()).add(ch[: plen + 1])

            memo: dict[tuple[Any, ...], float] = {}

            def _dfs_trie(node_p: tuple[Any, ...]) -> float:
                if node_p in memo:
                    return memo[node_p]
                ch_sum = sum(_dfs_trie(c_p) for c_p in children_by_parent.get(node_p, ()))
                res_v = max(s_map.get(node_p, 0.0), ch_sum)
                memo[node_p] = res_v
                return res_v

            return _dfs_trie(())

        def _reduce_notice_subtree(
            nd: dict[str, Any],
            *,
            cur_sess: Any,
            step_chain: tuple[Any, ...],
            raw_kind_low: str,
            is_ev_only: bool,
            frame_seq: Any,
            in_billing_envelope: bool = False,
            in_usage_container: bool = False,
            in_cost_container: bool = False,
            depth_n: int = 0,
        ) -> tuple[Any, dict[tuple[Any, ...], float]]:
            nonlocal notice_bad, bad_notice_sess_idx, bad_notice_step_idx
            if not isinstance(nd, dict) or depth_n > 16:
                if depth_n > 16:
                    notice_bad = True
                return cur_sess, {}
            nd_dups = nd.get("_json_dup_keys") if isinstance(nd.get("_json_dup_keys"), dict) else {}

            prev_sess = cur_sess
            loc_s_ok, loc_s_val = _extract_local_session_override(nd)
            if not loc_s_ok:
                if not in_billing_envelope:
                    notice_bad = True
                bad_notice_sess_idx += 1
                cur_sess = ("bad_notice_sess", bad_notice_sess_idx)
            elif loc_s_val is not None:
                cur_sess = loc_s_val

            anon_root_seg = ("anon_frame", str(frame_seq))

            def _strip_transparent_anon_segs(ch: tuple[Any, ...]) -> tuple[Any, ...]:
                return tuple(
                    seg
                    for seg in ch
                    if seg != anon_root_seg
                    and not (isinstance(seg, tuple) and len(seg) >= 1 and seg[0] == "list_slot")
                )

            if depth_n > 0 and cur_sess != prev_sess:
                kept_slots = tuple(
                    seg
                    for seg in step_chain
                    if isinstance(seg, tuple)
                    and len(seg) >= 1
                    and seg[0] in ("list_slot", "dup_sibling_slot")
                )
                cur_chain = ((anon_root_seg,) + kept_slots) if kept_slots else ()
            else:
                cur_chain = step_chain
            base_real_chain = _strip_transparent_anon_segs(cur_chain)
            loc_k_ok, loc_k_val = _extract_local_step_key(nd)
            if not loc_k_ok:
                if not in_billing_envelope:
                    notice_bad = True
                bad_notice_step_idx += 1
                bad_k: Any = ("bad_step_id", str(bad_notice_step_idx))
                if not (in_billing_envelope and depth_n == 0):
                    cur_chain = base_real_chain + (bad_k,)
            elif loc_k_val is not None:
                if not (in_billing_envelope and depth_n == 0) or loc_k_val[0] in (
                    "step_id",
                    "tool_call_id",
                    "item_id",
                ):
                    if not base_real_chain or base_real_chain[-1] != loc_k_val:
                        cur_chain = base_real_chain + (loc_k_val,)
                    else:
                        cur_chain = base_real_chain

            node_kind_low = raw_kind_low
            if depth_n > 0:
                sub_kind = str(nd.get("type") if "type" in nd else nd.get("event") or "").strip().lower()
                if sub_kind in ("tool", "tool_result"):
                    node_kind_low = sub_kind
            is_tool_kind = node_kind_low in ("tool", "tool_result")
            is_non_term_stream_root = node_kind_low not in (
                "result",
                "complete",
                "done",
                "turn.completed",
                "step_finish",
            )
            has_billing_env_step_tag = any(
                isinstance(seg, tuple)
                and len(seg) >= 1
                and seg[0] in ("step_id", "tool_call_id", "item_id")
                for seg in cur_chain
            )
            has_explicit_step_id_tag = has_billing_env_step_tag or any(
                isinstance(seg, tuple)
                and len(seg) >= 1
                and seg[0] in ("request_id", "bad_step_id")
                for seg in cur_chain
            )
            has_inc_step_tag = has_explicit_step_id_tag or any(
                isinstance(seg, tuple) and len(seg) >= 1 and seg[0] in _INCREMENTAL_STEP_KEY_TAGS
                for seg in cur_chain
            )

            local_inc_usd = 0.0
            own_mu_inc = 0.0
            own_ev_inc = 0.0
            own_step_val = 0.0
            has_local_step_cost_key = False
            has_explicit_sc_key = False
            should_record_step = False

            if in_billing_envelope and depth_n == 0 and not (is_non_term_stream_root and has_billing_env_step_tag):
                if has_billing_env_step_tag or is_non_term_stream_root:
                    sc_root_vals: list[Any] = []
                    if isinstance(nd_dups.get("step_cost_usd"), list):
                        sc_root_vals.extend(nd_dups["step_cost_usd"])
                    elif "step_cost_usd" in nd:
                        sc_root_vals.append(nd.get("step_cost_usd"))
                    for v_scr in sc_root_vals:
                        if v_scr is None or isinstance(v_scr, (dict, list)):
                            continue
                        has_local_step_cost_key = True
                        has_explicit_sc_key = True
                        _ok_scr, fl_scr = cli_events.safe_nonneg_cost_usd(v_scr)
                        if fl_scr > local_inc_usd:
                            local_inc_usd = fl_scr
                    root_mu_step = 0.0
                    for mu_k_r in ("modelUsage", "model_usage"):
                        if mu_k_r in nd or mu_k_r in nd_dups:
                            mu_probe_r: dict[str, Any] = {}
                            if mu_k_r in nd:
                                mu_probe_r["modelUsage"] = nd.get(mu_k_r)
                            if isinstance(nd_dups.get(mu_k_r), list):
                                mu_probe_r["_json_dup_keys"] = {"modelUsage": nd_dups[mu_k_r]}
                            saved_nb_r = notice_bad
                            _, mu_st_r = _price_mu_probe(mu_probe_r)
                            notice_bad = saved_nb_r
                            if mu_st_r > root_mu_step:
                                root_mu_step = mu_st_r
                    own_mu_inc = root_mu_step
                    own_step_val = max(local_inc_usd, own_mu_inc)
                    should_record_step = own_step_val > 0.0 and (has_explicit_sc_key or own_mu_inc > 0.0)
            else:
                local_mu_total = 0.0
                local_mu_step = 0.0
                for mu_k in ("modelUsage", "model_usage"):
                    if mu_k in nd or mu_k in nd_dups:
                        mu_probe: dict[str, Any] = {}
                        if mu_k in nd:
                            mu_probe["modelUsage"] = nd.get(mu_k)
                        if isinstance(nd_dups.get(mu_k), list):
                            mu_probe["_json_dup_keys"] = {"modelUsage": nd_dups[mu_k]}
                        saved_nb = notice_bad
                        mu_tot_v, mu_st_v = _price_mu_probe(mu_probe)
                        if in_billing_envelope:
                            notice_bad = saved_nb
                        if mu_tot_v > local_mu_total:
                            local_mu_total = mu_tot_v
                        if mu_st_v > local_mu_step:
                            local_mu_step = mu_st_v
                        if not in_billing_envelope:
                            _record_cum_sess(cur_sess, mu_tot_v)

                local_ev_tok_fl = 0.0
                allow_tok_here = (not in_usage_container) and (
                    (not in_billing_envelope) or is_tool_kind or has_billing_env_step_tag
                )
                if allow_tok_here:
                    for uk in ("usage", "tokens"):
                        raw_u_cands: list[Any] = []
                        if isinstance(nd_dups.get(uk), list):
                            if not in_billing_envelope:
                                notice_bad = True
                            raw_u_cands.extend(nd_dups[uk])
                        elif uk in nd:
                            raw_u_cands.append(nd.get(uk))
                        for raw_u in raw_u_cands:
                            if raw_u is None:
                                continue
                            if not isinstance(raw_u, dict):
                                if not in_billing_envelope:
                                    notice_bad = True
                                continue
                            for norm_u, cok_u in cli_events._coerce_opencode_or_std_usage_dict(raw_u):
                                if (not cok_u or norm_u.get("_json_dup_conflict")) and not in_billing_envelope:
                                    notice_bad = True
                                _, _, _, _, u_min_n = _extract_cli_billing(
                                    profile,
                                    raw_out,
                                    0,
                                    0,
                                    cli_events.Reply(billing=[{"usage": norm_u, "_incomplete_step": True}]),
                                    _skip_raw_history=True,
                                    _precomputed_activity=(False, False, False),
                                )
                                if u_min_n > local_ev_tok_fl:
                                    local_ev_tok_fl = u_min_n
                                if not in_billing_envelope:
                                    _record_cum_sess(cur_sess, u_min_n)

                cum_scalar_keys = (
                    cli_events._EXPLICIT_USD_CONTAINER_SCALAR_KEYS
                    if in_cost_container
                    else ("total_cost_usd", "cost_usd", "costUSD")
                )
                if not in_billing_envelope:
                    for tc_k in cum_scalar_keys:
                        if tc_k == "step_cost_usd":
                            continue
                        tc_vals_n: list[Any] = []
                        if isinstance(nd_dups.get(tc_k), list):
                            tc_vals_n.extend(nd_dups[tc_k])
                        elif tc_k in nd:
                            tc_vals_n.append(nd.get(tc_k))
                        for tcv_n in tc_vals_n:
                            if tcv_n is None or isinstance(tcv_n, (dict, list)):
                                continue
                            ok_tcn, fl_tcn = cli_events.safe_nonneg_cost_usd(tcv_n)
                            if not ok_tcn:
                                notice_bad = True
                            if fl_tcn > 0.0:
                                _record_cum_sess(cur_sess, fl_tcn)

                has_node_total_cost = ("total_cost_usd" in nd) or ("total_cost_usd" in nd_dups)
                allow_scalar_cost_inc = (
                    (is_tool_kind or (has_billing_env_step_tag if in_billing_envelope else bool(cur_chain)))
                    and not has_node_total_cost
                )
                inc_keys = ("step_cost_usd", "cost") if allow_scalar_cost_inc else ("step_cost_usd",)
                for ik in inc_keys:
                    vals_i: list[Any] = []
                    if isinstance(nd_dups.get(ik), list):
                        vals_i.extend(nd_dups[ik])
                    elif ik in nd:
                        vals_i.append(nd.get(ik))
                    for vi in vals_i:
                        if vi is None or isinstance(vi, (dict, list)):
                            continue
                        has_local_step_cost_key = True
                        if ik == "step_cost_usd":
                            has_explicit_sc_key = True
                        ok_i, fl_i = cli_events.safe_nonneg_cost_usd(vi)
                        if not ok_i and not in_billing_envelope:
                            notice_bad = True
                        if fl_i > local_inc_usd:
                            local_inc_usd = fl_i
                        if not in_billing_envelope and fl_i > 0.0:
                            _record_cum_sess(cur_sess, fl_i)

                if not in_billing_envelope and not allow_scalar_cost_inc and ("cost" in nd or "cost" in nd_dups):
                    c_vals_cum: list[Any] = []
                    if isinstance(nd_dups.get("cost"), list):
                        c_vals_cum.extend(nd_dups["cost"])
                    elif "cost" in nd:
                        c_vals_cum.append(nd.get("cost"))
                    for vc_cum in c_vals_cum:
                        if vc_cum is None or isinstance(vc_cum, (dict, list)):
                            continue
                        ok_cc, fl_cc = cli_events.safe_nonneg_cost_usd(vc_cum)
                        if not ok_cc:
                            notice_bad = True
                        if fl_cc > 0.0:
                            _record_cum_sess(cur_sess, fl_cc)

                own_mu_inc = max(
                    local_mu_step,
                    local_mu_total
                    if (
                        (is_tool_kind or has_billing_env_step_tag)
                        if in_billing_envelope
                        else (is_tool_kind or has_inc_step_tag)
                    )
                    else 0.0,
                )
                own_ev_inc = (
                    (local_ev_tok_fl if (is_tool_kind or has_billing_env_step_tag) else 0.0)
                    if in_billing_envelope
                    else (
                        local_ev_tok_fl
                        if (is_tool_kind or has_inc_step_tag or (is_ev_only and bool(cur_chain)))
                        else 0.0
                    )
                )
                own_step_val = max(local_inc_usd, own_mu_inc, own_ev_inc)
                should_record_step = own_step_val > 0.0 and (
                    not in_billing_envelope
                    or has_explicit_sc_key
                    or local_mu_step > 0.0
                    or has_billing_env_step_tag
                    or is_tool_kind
                )

            same_sess_all_desc: dict[tuple[Any, ...], float] = {}
            child_container_keys = (*cli_events._EXPLICIT_USD_NESTED_CONTAINER_KEYS, "cost")
            for sk in child_container_keys:
                raw_subs: list[Any] = []
                if isinstance(nd_dups.get(sk), list):
                    raw_subs.extend(nd_dups[sk])
                elif sk in nd:
                    raw_subs.append(nd.get(sk))
                for sub_i, raw_sub in enumerate(raw_subs):
                    if not isinstance(raw_sub, (dict, list)):
                        continue
                    idx_dicts, sub_ovf = _iter_indexed_container_dicts(raw_sub)
                    if sub_ovf:
                        notice_bad = True
                    next_in_usage = in_usage_container or (sk in ("usage", "tokens"))
                    next_in_cost = in_cost_container or (sk in ("cost", "billing"))
                    is_list_sub = isinstance(raw_sub, list)
                    coarse_sib_counts: dict[tuple[Any, tuple[str, str]], int] = {}
                    sib_ident: dict[str, tuple[Any, tuple[str, str] | None, bool]] = {}
                    if is_list_sub:
                        for idx_p_pre, sd_pre in idx_dicts:
                            if idx_p_pre is None:
                                continue
                            ok_wi, eff_s_pre, eff_k_pre = _resolve_wrapper_identity(sd_pre, cur_sess, depth_n + 1)
                            is_coarse_dup_cand = bool(
                                ok_wi
                                and eff_k_pre is not None
                                and eff_k_pre[0] in ("turn_id", "request_id", "message_id")
                                and not _is_pure_coarse_wrapper_over_fine_step(sd_pre, depth_n + 1)
                            )
                            sib_ident[idx_p_pre] = (eff_s_pre, eff_k_pre, is_coarse_dup_cand)
                            if is_coarse_dup_cand:
                                c_key = (eff_s_pre, eff_k_pre)
                                coarse_sib_counts[c_key] = coarse_sib_counts.get(c_key, 0) + 1
                    for idx_pfx, sd in idx_dicts:
                        child_chain = cur_chain
                        if is_list_sub and idx_pfx is not None:
                            slot_label = (
                                f"{sk}[{idx_pfx}]"
                                if len(raw_subs) == 1
                                else f"{sk}#{sub_i}[{idx_pfx}]"
                            )
                            ok_sdk, sdk_val = _extract_local_step_key(sd)
                            eff_sd_sess, eff_sdk, is_cd = sib_ident.get(idx_pfx, (cur_sess, None, False))
                            if (
                                is_cd
                                and eff_sdk is not None
                                and coarse_sib_counts.get((eff_sd_sess, eff_sdk), 0) >= 2
                            ):
                                base_dup_ch = cur_chain if cur_chain else (anon_root_seg,)
                                child_chain = base_dup_ch + (("dup_sibling_slot", slot_label),)
                            elif ok_sdk and sdk_val is None:
                                if cur_chain:
                                    child_chain = cur_chain + (("list_slot", slot_label),)
                                else:
                                    child_chain = (
                                        anon_root_seg,
                                        ("list_slot", slot_label),
                                    )
                        ch_sess, ch_all = _reduce_notice_subtree(
                            sd,
                            cur_sess=cur_sess,
                            step_chain=child_chain,
                            raw_kind_low=node_kind_low,
                            is_ev_only=is_ev_only,
                            frame_seq=frame_seq,
                            in_billing_envelope=in_billing_envelope,
                            in_usage_container=next_in_usage,
                            in_cost_container=next_in_cost,
                            depth_n=depth_n + 1,
                        )
                        if ch_sess == cur_sess:
                            for n_ck, n_cv in ch_all.items():
                                if n_cv > same_sess_all_desc.get(n_ck, 0.0):
                                    same_sess_all_desc[n_ck] = n_cv

            if should_record_step:
                eff_chain = cur_chain
                rec_val = own_step_val
                has_trailing_anon_slot = bool(
                    eff_chain
                    and isinstance(eff_chain[-1], tuple)
                    and len(eff_chain[-1]) >= 1
                    and eff_chain[-1][0] == "list_slot"
                )
                is_anon_or_wrapper = (not eff_chain) or (eff_chain[0] == anon_root_seg) or has_trailing_anon_slot
                if is_anon_or_wrapper:
                    real_pfx = _strip_transparent_anon_segs(eff_chain)
                    desc_k = _find_unique_descendant_step_key(nd, depth_n)
                    target_desc_ch = real_pfx + ((desc_k,) if desc_k is not None else ())
                    if desc_k is not None and (
                        not same_sess_all_desc
                        or all(
                            len(ck) >= len(target_desc_ch) and ck[: len(target_desc_ch)] == target_desc_ch
                            for ck in same_sess_all_desc
                        )
                    ):
                        eff_chain = target_desc_ch
                    elif has_local_step_cost_key or own_mu_inc > 0.0 or own_ev_inc > 0.0:
                        base_anon_ch = eff_chain if eff_chain else (anon_root_seg,)
                        if same_sess_all_desc:
                            all_sub_sum = _eval_session_step_trie(same_sess_all_desc)
                            rec_val = max(0.0, own_step_val - all_sub_sum)
                            eff_chain = base_anon_ch + (("_parent_residual", str(depth_n)),)
                        else:
                            eff_chain = base_anon_ch
                    else:
                        eff_chain = ()
                if eff_chain and rec_val > 1e-9:
                    _record_step_trie_entry(cur_sess, eff_chain, rec_val)
                    if rec_val > same_sess_all_desc.get(eff_chain, 0.0):
                        same_sess_all_desc[eff_chain] = rec_val
            return cur_sess, same_sess_all_desc

        for nev in decoded.notice_events:
            if not isinstance(nev, dict):
                continue
            notice_frame_idx += 1
            if "_notice_ambient_sess" in nev:
                if not bool(nev.get("_notice_sess_ok", True)):
                    notice_bad = True
                eff_ns = nev.get("_notice_ambient_sess")
                if isinstance(eff_ns, str):
                    amb_notice_sess = eff_ns
            else:
                raw_np = nev.get("part") if isinstance(nev.get("part"), dict) else None
                ns_ok, ns_val = cli_events.resolve_event_session_scope(nev, part=raw_np)
                if not ns_ok:
                    notice_bad = True
                    bad_notice_sess_idx += 1
                    eff_ns = ("bad_notice_sess", bad_notice_sess_idx)
                elif ns_val is not None:
                    amb_notice_sess = ns_val
                    eff_ns = ns_val
                else:
                    eff_ns = amb_notice_sess

            nf, nok, _nfl = cli_events.extract_nested_explicit_usd_floor(nev)
            if nf and not nok:
                notice_bad = True

            is_ev_only = "type" not in nev and "event" in nev
            raw_kind_low = str(nev.get("type") if "type" in nev else nev.get("event") or "").strip().lower()
            n_uuid = _extract_valid_frame_uuid(nev, flag_bad=True)
            n_fseq: Any = f"uuid:{n_uuid}" if n_uuid else notice_frame_idx
            _reduce_notice_subtree(
                nev,
                cur_sess=eff_ns,
                step_chain=(),
                raw_kind_low=raw_kind_low,
                is_ev_only=is_ev_only,
                frame_seq=n_fseq,
            )

        if not _skip_raw_history and raw_out:
            proto_raw_n = _protocol(profile)
            try:
                p_raw_n = cli_events.loads_billing_json(raw_out)
                raw_recs_n = p_raw_n if isinstance(p_raw_n, list) else [p_raw_n]
            except ValueError:
                raw_recs_n = []
                for ln_rn in cli_events.split_jsonl_lines(raw_out):
                    if ln_rn.strip().startswith("{"):
                        try:
                            raw_recs_n.append(cli_events.loads_billing_json(ln_rn))
                        except ValueError:
                            pass
            raw_amb_n: Any = None
            for rev in raw_recs_n:
                if not isinstance(rev, dict):
                    continue
                rk_n = cli_events.resolve_protocol_event_kind(proto_raw_n, rev)
                if rk_n in (
                    "debug",
                    "log",
                    "progress",
                    "tool",
                    "tool_result",
                    cli_events._INTERNAL_BILLING_NOTICE_KIND,
                ):
                    if rk_n == cli_events._INTERNAL_BILLING_NOTICE_KIND:
                        rp_n = rev.get("part") if isinstance(rev.get("part"), dict) else None
                        rs_ok, rs_val = cli_events.resolve_event_session_scope(rev, part=rp_n)
                        if rs_ok and rs_val is not None:
                            raw_amb_n = rs_val
                    continue
                rp_n = rev.get("part") if isinstance(rev.get("part"), dict) else None
                rs_ok, rs_val = cli_events.resolve_event_session_scope(rev, part=rp_n)
                if not rs_ok:
                    bad_notice_sess_idx += 1
                    r_eff_sess: Any = ("bad_notice_sess", bad_notice_sess_idx)
                    raw_amb_n = r_eff_sess
                elif rs_val is not None:
                    raw_amb_n = rs_val
                    r_eff_sess = rs_val
                else:
                    r_eff_sess = raw_amb_n
                notice_frame_idx += 1
                r_uuid = _extract_valid_frame_uuid(rev, flag_bad=False)
                _ok_rk, r_loc_k = _extract_local_step_key(rev)
                r_fseq: Any = (
                    f"uuid:{r_uuid}"
                    if r_uuid
                    else (f"lk:{r_loc_k[0]}:{r_loc_k[1]}" if r_loc_k else notice_frame_idx)
                )
                r_kind_low = str(rev.get("type") if "type" in rev else rev.get("event") or "").strip().lower()
                _reduce_notice_subtree(
                    rev,
                    cur_sess=r_eff_sess,
                    step_chain=(),
                    raw_kind_low=r_kind_low,
                    is_ev_only=("type" not in rev and "event" in rev),
                    frame_seq=r_fseq,
                    in_billing_envelope=True,
                )
        else:
            for bev in decoded.billing:
                if not isinstance(bev, dict):
                    continue
                notice_frame_idx += 1
                b_sess = bev.get("_session_scope")
                b_kind_low = str(bev.get("type") if "type" in bev else bev.get("event") or "").strip().lower()
                b_uuid = _extract_valid_frame_uuid(bev, flag_bad=False)
                _ok_bk, b_loc_k = _extract_local_step_key(bev)
                b_fseq: Any = (
                    f"uuid:{b_uuid}"
                    if b_uuid
                    else (f"lk:{b_loc_k[0]}:{b_loc_k[1]}" if b_loc_k else notice_frame_idx)
                )
                _reduce_notice_subtree(
                    bev,
                    cur_sess=b_sess,
                    step_chain=(),
                    raw_kind_low=b_kind_low,
                    is_ev_only=("type" not in bev and "event" in bev),
                    frame_seq=b_fseq,
                    in_billing_envelope=True,
                )

        notice_floor_by_sess: dict[Any, float] = {}
        all_notice_sess = set(cum_notice_floor_by_sess.keys()) | set(direct_step_max_by_sess.keys())
        non_none_notice_sess = [sk for sk in all_notice_sess if sk is not None]
        if None in all_notice_sess and len(non_none_notice_sess) == 1:
            sole_s = non_none_notice_sess[0]
            if cum_notice_floor_by_sess.get(None, 0.0) > cum_notice_floor_by_sess.get(sole_s, 0.0):
                cum_notice_floor_by_sess[sole_s] = cum_notice_floor_by_sess[None]
            cum_notice_floor_by_sess.pop(None, None)
            none_steps = direct_step_max_by_sess.pop(None, {})
            if none_steps:
                sole_map = direct_step_max_by_sess.setdefault(sole_s, {})
                for n_ch, n_v in none_steps.items():
                    if n_v > sole_map.get(n_ch, 0.0):
                        sole_map[n_ch] = n_v
            all_notice_sess = set(cum_notice_floor_by_sess.keys()) | set(direct_step_max_by_sess.keys())
            non_none_notice_sess = [sk for sk in all_notice_sess if sk is not None]
        elif None in direct_step_max_by_sess and len(non_none_notice_sess) >= 2:
            none_steps_multi = direct_step_max_by_sess.pop(None, {})
            unmatched_none_steps: dict[tuple[Any, ...], float] = {}
            for n_ch, n_v in none_steps_multi.items():
                matched_s = [
                    s_ex
                    for s_ex in non_none_notice_sess
                    if n_ch in direct_step_max_by_sess.get(s_ex, {})
                ]
                if len(matched_s) == 1:
                    ex_map = direct_step_max_by_sess[matched_s[0]]
                    if n_v > ex_map.get(n_ch, 0.0):
                        ex_map[n_ch] = n_v
                elif len(matched_s) >= 2:
                    notice_bad = True
                    best_s_ex = max(
                        matched_s,
                        key=lambda sx: direct_step_max_by_sess[sx].get(n_ch, 0.0),
                    )
                    ex_map = direct_step_max_by_sess[best_s_ex]
                    if n_v > ex_map.get(n_ch, 0.0):
                        ex_map[n_ch] = n_v
                else:
                    unmatched_none_steps[n_ch] = n_v
            if unmatched_none_steps:
                direct_step_max_by_sess[("_unscoped_distinct_steps",)] = unmatched_none_steps
            all_notice_sess = set(cum_notice_floor_by_sess.keys()) | set(direct_step_max_by_sess.keys())
            non_none_notice_sess = [sk for sk in all_notice_sess if sk is not None]

        for s_key in all_notice_sess:
            s_step_sum = _eval_session_step_trie(direct_step_max_by_sess.get(s_key, {}))
            s_fl = max(cum_notice_floor_by_sess.get(s_key, 0.0), s_step_sum)
            if s_fl > 0.0 or s_key in cum_notice_floor_by_sess:
                notice_floor_by_sess[s_key] = s_fl
        if notice_floor_by_sess:
            scoped_notice_sum = sum(
                v for k, v in notice_floor_by_sess.items() if k is not None
            )
            unscoped_notice_val = notice_floor_by_sess.get(None, 0.0)
            sum_sess_notices = (
                max(scoped_notice_sum, unscoped_notice_val)
                if any(k is not None for k in notice_floor_by_sess)
                else unscoped_notice_val
            )
            if sum_sess_notices > notice_fl:
                notice_fl = sum_sess_notices
        return notice_bad, notice_fl, notice_floor_by_sess

    if found_usage or explicit_cost is not None:
        raw_usage_cost = (
            (estimate_cost_usd(profile, sum_in, sum_out, cached_input_tokens=sum_cached) + min_extra_usd)
            if found_usage
            else 0.0
        )
        usage_cost = max(0.0, raw_usage_cost - step_cost_floor_reduction)
        if found_usage and explicit_cost is not None and (explicit_cost + cost_after_last_tc) + 1e-9 < usage_cost:
            malformed_or_conflicting = True
            unresolved_ambiguity = True
        if malformed_or_conflicting and explicit_cost is not None:
            min_known = max(running_floor, explicit_cost + cost_after_last_tc)
        else:
            min_known = max(running_floor, usage_cost, (explicit_cost or 0.0) + cost_after_last_tc)
        obs_s_in = 0
        obs_s_out = 0
        if not _skip_raw_history:
            replay_bad, replay_floor = _reconcile_replay_history()
            if replay_bad:
                malformed_or_conflicting = True
                unresolved_ambiguity = True
                min_known = max(min_known, replay_floor)
            s_contra, obs_s_in, obs_s_out, obs_s_usd = _reconcile_streaming_usage_evidence()
            if s_contra or (found_usage and (obs_s_in > disp_in or obs_s_out > disp_out)) or (obs_s_usd > min_known + 1e-9):
                malformed_or_conflicting = True
                unresolved_ambiguity = True
                min_known = max(min_known, obs_s_usd)
                if found_usage:
                    disp_in = max(disp_in, obs_s_in)
                    disp_out = max(disp_out, obs_s_out)
        notice_bad, notice_floor_usd, notice_floor_by_sess = _compute_notice_billing_floor()
        cross_sess_notice_floor = notice_floor_usd
        has_foreign_notice_sess = False
        if notice_floor_by_sess:
            all_sess_keys = set(running_floor_by_sess.keys()) | set(notice_floor_by_sess.keys())
            non_none_sess = [sk for sk in all_sess_keys if sk is not None]
            if non_none_sess:
                scoped_sum = sum(
                    max(running_floor_by_sess.get(sk, 0.0), notice_floor_by_sess.get(sk, 0.0))
                    for sk in non_none_sess
                )
                unscoped_max = max(
                    running_floor_by_sess.get(None, 0.0),
                    notice_floor_by_sess.get(None, 0.0),
                )
                cross_sess_notice_floor = max(
                    cross_sess_notice_floor,
                    scoped_sum,
                    unscoped_max,
                )
            if any(isinstance(osk, str) for osk in seen_obj_sessions) and any(
                isinstance(nsk, str) and nsk not in seen_obj_sessions and nval > 0.0
                for nsk, nval in notice_floor_by_sess.items()
            ):
                has_foreign_notice_sess = True
        if notice_bad or has_foreign_notice_sess or cross_sess_notice_floor > min_known + 1e-9:
            malformed_or_conflicting = True
            unresolved_ambiguity = True
            min_known = max(min_known, cross_sess_notice_floor)
        (
            cli_has_output_activity,
            cli_step_zero_out_contradiction,
            cli_unfinished_trailing_turn,
        ) = (
            _precomputed_activity
            if _precomputed_activity is not None
            else _cli_stream_has_generated_activity(_protocol(profile), raw_out, decoded)
        )
        has_paid_in_rate = _max_input_usd_per_1m(profile) > 0 or profile.reservation_usd is not None
        has_paid_out_rate = profile.output_usd_per_1m > 0 or profile.reservation_usd is not None
        is_paid_unfinished_trailing_turn = profile_is_paid(profile) and cli_unfinished_trailing_turn
        is_paid_contradictory_zero_comp = (
            profile_is_paid(profile)
            and found_usage
            and (
                (has_paid_in_rate and est_in > 0 and disp_in == 0 and min_extra_usd == 0.0 and explicit_cost is None)
                or (has_paid_out_rate and cli_has_output_activity and disp_out == 0 and min_extra_usd == 0.0)
                or (has_paid_out_rate and cli_step_zero_out_contradiction)
            )
        )
        is_paid_all_zero = (
            profile_is_paid(profile)
            and explicit_cost is None
            and est_in > 0
            and disp_in == 0
            and disp_out == 0
            and min_extra_usd == 0.0
        )
        opaque = profile.reservation_usd is not None and not any((
            profile.input_usd_per_1m, profile.output_usd_per_1m, profile.cached_input_usd_per_1m
        )) and explicit_cost is None
        # A terminal parent bill does not establish whether it covers children.
        # Preserve the known lower bound for overrun handling in _dispatch_cli.
        exact_cost: float | None = None if (
            opaque
            or unresolved_ambiguity
            or malformed_or_conflicting
            or truncated_jsonl
            or is_paid_all_zero
            or is_paid_contradictory_zero_comp
            or is_paid_unfinished_trailing_turn
            or decoded.delegation_seen
        ) else min_known
        return (
            (disp_in if found_usage else max(est_in, obs_s_in)),
            (disp_out if found_usage else max(est_out, obs_s_out)),
            (disp_cached if found_usage else 0),
            exact_cost,
            min_known,
        )
    notice_bad_fb, notice_floor_fb, _ = _compute_notice_billing_floor()
    if not _skip_raw_history:
        fb_bad, fb_floor = _reconcile_replay_history()
        _, obs_fb_in, obs_fb_out, obs_fb_usd = _reconcile_streaming_usage_evidence()
        best_fb_floor = max(fb_floor, obs_fb_usd, notice_floor_fb)
        if fb_bad or notice_bad_fb or best_fb_floor > 0.0 or obs_fb_in > 0 or obs_fb_out > 0:
            return max(est_in, obs_fb_in), max(est_out, obs_fb_out), 0, None, best_fb_floor
    elif notice_bad_fb or notice_floor_fb > 0.0:
        return est_in, est_out, 0, None, notice_floor_fb
    # JSON output was explicitly requested, yet no valid billing record was emitted (e.g. crash/truncated stdout):
    # return exact_cost=None so the store conservatively retains the reservation without fabricating measured overrun.
    return est_in, est_out, 0, (None if profile_is_paid(profile) else 0.0), 0.0


def _model_matches(profile: ModelProfile, actual: str) -> bool:
    expected = _model(profile).split("/")[-1].lower()
    observed = actual.split("/")[-1].lower()
    # Providers can report a dated release for a configured stable slug.
    return observed == expected or bool(re.fullmatch(re.escape(expected) + r"-(?:\d{8}|\d{4}-\d{2}-\d{2})", observed))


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
) -> ExecutionResult:
    if not profile.cli_bin:
        raise RouterError(f"profile {profile.name!r} missing cli_bin")
    cmd = [profile.cli_bin, *profile.cli_args]
    protocol = _protocol(profile)
    if protocol in _HELP_REQUIRED and protocol != "dsh" and not _model_args(profile.cli_args):
        offset = 2 if protocol in ("codex", "opencode") else 1
        cmd[offset:offset] = ["--model", profile.model]
    if protocol == "codex":
        from ..engines import codex_disable_mcp_args

        mcp_flags = codex_disable_mcp_args(allow_env_allowlist=True)
        if mcp_flags:
            pos = cmd.index("-") if "-" in cmd else len(cmd)
            cmd[pos:pos] = mcp_flags
        if scratch_dir is not None:
            pos = cmd.index("-") if "-" in cmd else len(cmd)
            cmd[pos:pos] = ["--add-dir", str(scratch_dir.resolve())]
    elif protocol in ("claude", "agy") and scratch_dir is not None and "--add-dir" not in cmd:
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
                        effective_max_budget = (
                            min(effective_max_budget, existing)
                            if effective_max_budget is not None
                            else existing
                        )
                except ValueError:
                    pass
            elif arg.startswith("--max-budget-usd="):
                flag_indices.append((i, True))
                try:
                    existing = float(arg.split("=", 1)[1])
                    if math.isfinite(existing) and existing >= 0:
                        effective_max_budget = (
                            min(effective_max_budget, existing)
                            if effective_max_budget is not None
                            else existing
                        )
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
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.0,
                error=cli_err,
                dispatched=False,
            )
    use_stdin = _transport(profile) == "stdin"
    if not use_stdin:
        cmd.append(prompt)
    try:
        kwargs = dict(cwd=str(cwd), env=_scrubbed_worker_env(profile, scratch_dir=scratch_dir),
                      input=prompt if use_stdin else None, timeout=timeout_sec)
        if runner is subprocess.run:
            proc = cli_events.monitored_run(cmd, progress=progress_callback, **kwargs)
        else:
            proc = runner(cmd, capture_output=True, text=True, check=False, **kwargs)
    except cli_events.LostLease as exc:
        started = bool(getattr(exc, "started", True))
        if not started:
            return ExecutionResult(
                False,
                "",
                125,
                profile.name,
                profile.model,
                actual_usd=0.0,
                known_usd=0.0,
                error="progress_lease_lost",
                uncertain=True,
                dispatched=False,
            )
        raw_ll_out = getattr(exc, "stdout", None)
        partial_out_ll = (
            raw_ll_out
            if isinstance(raw_ll_out, str)
            else (raw_ll_out.decode("utf-8", errors="replace") if isinstance(raw_ll_out, (bytes, bytearray)) else "")
        )
        est_in_ll = max(1, len(prompt.encode("utf-8")) // 4) if partial_out_ll else 0
        est_out_ll = max(0, len(partial_out_ll.encode("utf-8")) // 4) if partial_out_ll else 0
        partial_ll = (
            cli_events.decode(protocol, partial_out_ll)
            if (partial_out_ll and _cli_requests_json_output(profile.cli_args))
            else cli_events.Reply()
        )
        if partial_out_ll:
            est_in_ll, est_out_ll, cached_on_ll, _exact_on_ll, reported_ll_cost = _extract_cli_billing(
                profile, partial_out_ll, est_in_ll, est_out_ll, partial_ll
            )
        else:
            cached_on_ll = 0
            reported_ll_cost = 0.0
        has_known_ll = bool(
            partial_out_ll
            and (partial_ll.billing or reported_ll_cost > 0.0)
            and math.isfinite(reported_ll_cost)
            and reported_ll_cost >= 0.0
        )
        over_eff_ll = effective_max_budget is not None and reported_ll_cost > effective_max_budget + 1e-9
        actual_on_ll: float | None = (
            reported_ll_cost
            if (over_eff_ll and max_budget_usd is not None and reported_ll_cost > float(max_budget_usd) + 1e-9)
            else None
        )
        err_ll = (
            f"cli dispatch exceeded max_budget_usd ({reported_ll_cost:.6f} > {effective_max_budget:.6f})"
            if over_eff_ll
            else "progress_lease_lost"
        )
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
        partial_out = (
            raw_to_out
            if isinstance(raw_to_out, str)
            else (
                bytes(raw_to_out).decode("utf-8", errors="replace")
                if isinstance(raw_to_out, (bytes, bytearray))
                else ""
            )
        )
        est_in = max(1, len(prompt.encode("utf-8")) // 4)
        est_out = max(0, len(partial_out.encode("utf-8")) // 4)
        partial = cli_events.decode(protocol, partial_out) if _cli_requests_json_output(profile.cli_args) else cli_events.Reply()
        est_in, est_out, cached_on_to, _exact_on_to, reported_cost = _extract_cli_billing(
            profile, partial_out, est_in, est_out, partial
        )
        over_eff = effective_max_budget is not None and reported_cost > effective_max_budget + 1e-9
        # A timed-out subprocess may have emitted incomplete billing; retain full reservation (None)
        # unless reported_cost strictly exceeds the full reservation cap.
        actual_on_timeout: float | None = (
            reported_cost
            if (over_eff and max_budget_usd is not None and reported_cost > float(max_budget_usd) + 1e-9)
            else None
        )
        err_msg = (
            f"cli dispatch exceeded max_budget_usd ({reported_cost:.6f} > {effective_max_budget:.6f})"
            if over_eff
            else f"CLI execution timed out after {timeout_sec}s"
        )
        return ExecutionResult(
            ok=False,
            output=partial_out,
            usage_source="reserved",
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
    if (
        not safe_failure
        and proc.returncode != 0
        and structured
        and (not decoded.failure or decoded.failure == "worker_reported_failure")
    ):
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
    est_in, est_out, cached_in, exact_cost, min_known_cost = _extract_cli_billing(
        profile, out, est_in, est_out, decoded, _packing_ub_box=packing_ub_box
    )
    drift = any(not _model_matches(profile, actual) for actual in decoded.models)
    if structured and not (decoded.output or decoded.billing or decoded.failure):
        decoded.failure = "missing_cli_result"

    # On non-zero CLI exit or structured failure event with JSON/JSONL output, a partial stream may have stopped before final billing
    if (proc.returncode != 0 or decoded.failure) and _cli_requests_json_output(profile.cli_args) and profile_is_paid(profile):
        exact_cost = None
    budget_err = ""
    if effective_max_budget is not None and min_known_cost > effective_max_budget + 1e-9:
        budget_err = f"cli dispatch exceeded max_budget_usd ({min_known_cost:.6f} > {effective_max_budget:.6f})"
    elif (
        effective_max_budget is not None
        and packing_ub_box
        and max(min_known_cost, packing_ub_box[0]) > effective_max_budget + 1e-9
    ):
        budget_err = (
            f"cli dispatch exceeded max_budget_usd under uncertified bundle packing "
            f"({max(min_known_cost, packing_ub_box[0]):.6f} > {effective_max_budget:.6f})"
        )
    # When exact_cost is None (ambiguous/incomplete billing), only substitute min_known_cost if it exceeds
    # the caller's full reservation cap (max_budget_usd); otherwise keep None so the store retains reserved_usd!
    actual_out_cost: float | None = (
        min_known_cost
        if (
            budget_err
            and (
                exact_cost is not None
                or (max_budget_usd is not None and min_known_cost > float(max_budget_usd) + 1e-9)
            )
        )
        else exact_cost
    )
    ok = proc.returncode == 0 and not budget_err and not decoded.failure and not drift
    auth_codes = ("auth_required", "permission_denied", "quota_or_rate_limit", "model_unavailable")
    cli_auth_code = (
        safe_failure
        if safe_failure in auth_codes
        else (decoded.failure if decoded.failure in auth_codes else "")
    )
    has_non_error_or_usage_event = any(
        isinstance(b, dict)
        and (
            bool(b.get("usage"))
            or bool(b.get("total_cost_usd"))
            or bool(b.get("cost_usd"))
            or bool(b.get("cost"))
            or (isinstance(b.get("num_turns"), (int, float)) and not isinstance(b.get("num_turns"), bool) and b["num_turns"] > 0)
            or (not b.get("is_error") and b.get("type") not in ("error", "turn.failed"))
        )
        for b in decoded.billing
    )
    has_cli_out, has_cli_tool, has_cli_activity = _cli_stream_has_generated_activity(protocol, out, decoded)
    has_unparseable_json_line = False
    has_non_error_structured_event = False
    _PRE_INF_ALLOWED_TYPES = frozenset({"error", "turn.failed", "system", "thread.started", "session.started", "session.created"})
    if structured and out:
        for _raw_ln in cli_events.split_jsonl_lines(out):
            _s_ln = _raw_ln.strip()
            if not _s_ln:
                continue
            if _s_ln.startswith(("{", "[")):
                try:
                    _parsed_obj = cli_events.loads_billing_json(_s_ln)
                except ValueError:
                    has_unparseable_json_line = True
                    break
                if isinstance(_parsed_obj, dict):
                    _ev_type = str(_parsed_obj.get("type") or "").strip().lower()
                    _is_err_res = _ev_type == "result" and _parsed_obj.get("is_error") is True
                    if not (_ev_type in _PRE_INF_ALLOWED_TYPES or _is_err_res):
                        has_non_error_structured_event = True
                else:
                    has_non_error_structured_event = True
            else:
                # Non-JSON line on stdout in structured mode is only safe if it is itself a pure provider failure text
                if not cli_events.classify_provider_failure_text(_s_ln):
                    has_non_error_structured_event = True
    has_non_error_output = bool(
        has_cli_tool
        or has_cli_activity
        or has_non_error_structured_event
        or getattr(decoded, "delegation_seen", False)
        or (
            (bool(decoded.output) or has_cli_out)
            and not (
                structured
                and decoded.billing
                and all(isinstance(b, dict) and b.get("is_error") is True for b in decoded.billing)
            )
        )
    )
    pre_inf_auth = bool(
        not ok
        and not budget_err
        and not drift
        and cli_auth_code
        and not decoded.models
        and not has_unparseable_json_line
        and not has_non_error_or_usage_event
        and not has_non_error_output
        and (not out if not structured else True)
        and min_known_cost == 0.0
        and (exact_cost is None or exact_cost == 0.0)
    )
    return ExecutionResult(
        ok=ok,
        output=decoded.output,
        usage_source=(
            "zero_token_auth_error"
            if pre_inf_auth
            else ((protocol + ":usage") if exact_cost is not None else "reserved")
        ),
        session_id=decoded.session,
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
            else (
                float(min_known_cost)
                if ((decoded.billing or min_known_cost > 0.0) and math.isfinite(min_known_cost) and min_known_cost >= 0.0)
                else None
            )
        ),
        provider_failure_code=cli_auth_code,
        pre_inference_auth_failure=pre_inf_auth,
        error="" if ok else (budget_err or safe_failure or decoded.failure or f"exit_code={proc.returncode}"),
    )


def _run_git_with_deadline(
    args: list[str],
    cwd: Path,
    deadline: float | None,
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[], bool] | None = None,
) -> tuple[int, str, str]:
    def _git_lease_lost() -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if progress_callback is not None:
            try:
                if not progress_callback():
                    return True
            except Exception:
                return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        return False

    if _git_lease_lost():
        return 125, "", "progress_lease_lost"
    if deadline is not None:
        rem: float | None = deadline - time.monotonic()
        if rem <= 0:
            return 124, "", "structured edit deadline exceeded"
    else:
        rem = None
    proc = subprocess.Popen(
        ["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args[1:]],
        cwd=str(cwd),
        env={k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if cancel_event is None and progress_callback is None:
        try:
            stdout, stderr = proc.communicate(timeout=rem)
            return proc.returncode or 0, stdout or "", stderr or ""
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            return 124, "", "structured edit deadline exceeded"

    out_acc = ""
    err_acc = ""
    while True:
        if _git_lease_lost():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.communicate(timeout=1)
            except Exception:
                pass
            return 125, "", "progress_lease_lost"
        if deadline is not None:
            rem_step = deadline - time.monotonic()
            if rem_step <= 0:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    proc.communicate(timeout=1)
                except Exception:
                    pass
                return 124, "", "structured edit deadline exceeded"
            wait_s = min(0.1, rem_step)
        else:
            wait_s = 0.1
        try:
            stdout, stderr = proc.communicate(timeout=wait_s)
            out_acc += stdout or ""
            err_acc += stderr or ""
            return proc.returncode or 0, out_acc, err_acc
        except subprocess.TimeoutExpired as te_g:
            if isinstance(te_g.stdout, str):
                out_acc = cli_events._merge_stream_text(out_acc, te_g.stdout)
            if isinstance(te_g.stderr, str):
                err_acc = cli_events._merge_stream_text(err_acc, te_g.stderr)


def _apply_structured_edits_if_present(
    content: str,
    cwd: Path,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[], bool] | None = None,
) -> str | None:
    """If an HTTP model returned a JSON edit bundle, apply files strictly within ``cwd`` and commit.

    Expected JSON format:
    ``{"edits": [{"path": "rel/file.py", "content": "..."}], "commit_message": "..."}``
    Returns error message on invalid/unsafe bundle, or ``None`` if applied/no bundle.
    """
    def _edit_cancelled() -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if progress_callback is not None:
            try:
                if not progress_callback():
                    return True
            except Exception:
                return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        return False

    if _edit_cancelled():
        return "progress_lease_lost"
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("edits"), list) or not obj["edits"]:
        return None

    root = cwd.resolve()
    planned_writes: list[tuple[Path, str, str]] = []
    for item in obj["edits"]:
        if not isinstance(item, dict):
            return "invalid_edit_entry"
        rel = str(item.get("path") or "").strip()
        file_content = item.get("content")
        if not rel or not isinstance(file_content, str):
            return "invalid_edit_path_or_content"
        target = (root / rel).resolve()
        try:
            rel_target = target.relative_to(root)
        except ValueError:
            return f"edit_path_escape:{rel}"
        if target == root:
            return "invalid_edit_path_or_content"
        if any(p.casefold() == ".git" for p in rel_target.parts):
            return "cannot modify .git metadata"
        planned_writes.append((target, file_content, rel_target.as_posix()))

    written: list[str] = []
    for target, file_content, rel_posix in planned_writes:
        if _edit_cancelled():
            return "progress_lease_lost"
        if deadline is not None and time.monotonic() >= deadline:
            return "structured edit deadline exceeded"
        target.parent.mkdir(parents=True, exist_ok=True)
        if _edit_cancelled():
            return "progress_lease_lost"
        if deadline is not None and time.monotonic() >= deadline:
            return "structured edit deadline exceeded"
        target.write_text(file_content, encoding="utf-8")
        written.append(rel_posix)

    if (root / ".git").exists():
        if _edit_cancelled():
            return "progress_lease_lost"
        if deadline is not None and time.monotonic() >= deadline:
            return "structured edit deadline exceeded"
        rc_add, _out_add, err_add = _run_git_with_deadline(
            ["git", "-C", str(root), "add", "--", *written],
            root,
            deadline,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )
        if rc_add == 125:
            return "progress_lease_lost"
        if rc_add != 0:
            return f"git_add_failed:{err_add.strip()}"
        if _edit_cancelled():
            return "progress_lease_lost"
        if deadline is not None and time.monotonic() >= deadline:
            return "structured edit deadline exceeded"
        msg = str(obj.get("commit_message") or "kapi-v3: apply model edits").strip()
        rc_cm, out_cm, err_cm = _run_git_with_deadline(
            ["git", "-c", "commit.gpgsign=false", "-C", str(root), "commit", "-m", msg],
            root,
            deadline,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )
        if rc_cm == 125:
            return "progress_lease_lost"
        if rc_cm != 0:
            return f"git_commit_failed:{err_cm.strip() or out_cm.strip()}"
    return None


_NATIVE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List relative file paths in the isolated workspace.",
            "parameters": {
                "type": "object",
                "properties": {"subdir": {"type": "string", "default": "."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file inside the workspace or $KAPI_SCRATCH_DIR (supports optional 1-indexed start_line/end_line pagination).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_files",
            "description": "Search text/regex pattern across files in the workspace (skips .git).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "subdir": {"type": "string", "default": "."},
                    "max_matches": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or overwrite a file inside the workspace or $KAPI_SCRATCH_DIR.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact substring in a workspace or $KAPI_SCRATCH_DIR file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the isolated workspace (supports localhost loopback and $KAPI_SCRATCH_DIR).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


def _resolve_in_cwd(cwd: Path, rel: str, *, scratch_dir: Path | None = None) -> Path:
    root = cwd.resolve()
    raw_p = Path(rel)
    if scratch_dir is not None and raw_p.is_absolute():
        sroot = scratch_dir.resolve()
        target_s = raw_p.resolve()
        try:
            rel_s = target_s.relative_to(sroot)
        except ValueError:
            pass
        else:
            if any(p.casefold() == ".git" for p in rel_s.parts):
                raise RouterError("cannot modify .git metadata or read it directly")
            return target_s
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise RouterError(f"path escapes workspace: {rel}") from exc
    if any(p.casefold() == ".git" for p in target.relative_to(root).parts):
        raise RouterError("cannot modify .git metadata or read it directly")
    return target


def _reject_json_constant(const: str) -> Any:
    raise ValueError(f"nonstandard_json_constant:{const}")


def _is_valid_utf8_str(s: str) -> bool:
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _json_within_max_depth(val: Any, *, depth: int = 0, max_depth: int = 64) -> bool:
    if depth > max_depth:
        return False
    if type(val) is list or isinstance(val, list):
        return all(_json_within_max_depth(item, depth=depth + 1, max_depth=max_depth) for item in val)
    if type(val) is dict or isinstance(val, dict):
        return all(_json_within_max_depth(v, depth=depth + 1, max_depth=max_depth) for v in val.values())
    return True


def _is_strict_json_value(val: Any, *, depth: int = 0) -> bool:
    if depth > 64:
        return False
    if val is None or type(val) in (bool, int):
        return True
    if type(val) is str:
        return _is_valid_utf8_str(val)
    if type(val) is float:
        return math.isfinite(val)
    if type(val) is list:
        return all(_is_strict_json_value(item, depth=depth + 1) for item in val)
    if type(val) is dict:
        return all(
            type(k) is str and _is_valid_utf8_str(k) and _is_strict_json_value(v, depth=depth + 1)
            for k, v in val.items()
        )
    return False


def _is_valid_rel_file_arg(val: Any) -> bool:
    return (
        type(val) is str
        and bool(val.strip())
        and _is_valid_utf8_str(val)
        and "\x00" not in val
        and not val.strip().endswith(("/", "\\"))
    )


def _fs_is_case_insensitive(root: Path) -> bool:
    root_str = str(root)
    swapped_chars: list[str] = []
    changed = False
    for ch in root_str:
        if "a" <= ch <= "z":
            swapped_chars.append(ch.upper())
            changed = True
        elif "A" <= ch <= "Z":
            swapped_chars.append(ch.lower())
            changed = True
        else:
            swapped_chars.append(ch)
    if changed:
        swapped = "".join(swapped_chars)
        try:
            if os.path.exists(swapped) and os.path.samestat(os.stat(root_str), os.stat(swapped)):
                return True
            return False
        except OSError:
            pass
    return os.name == "nt" or sys.platform == "darwin"


def _validate_native_tool_args(name: str, args: dict[str, Any]) -> bool:
    if name == "list_files":
        return set(args).issubset({"subdir"}) and (
            "subdir" not in args
            or (
                type(args["subdir"]) is str
                and _is_valid_utf8_str(args["subdir"])
                and "\x00" not in args["subdir"]
            )
        )
    if name == "read_file":
        if not set(args).issubset({"path", "start_line", "end_line"}) or "path" not in args:
            return False
        if not _is_valid_rel_file_arg(args["path"]):
            return False
        sl = args.get("start_line")
        el = args.get("end_line")
        if sl is not None and (type(sl) is not int or sl < 1):
            return False
        if el is not None and (type(el) is not int or el < 1):
            return False
        if sl is not None and el is not None and sl > el:
            return False
        return True
    if name == "grep_files":
        if not set(args).issubset({"pattern", "subdir", "max_matches"}) or "pattern" not in args:
            return False
        if type(args["pattern"]) is not str or not args["pattern"] or not _is_valid_utf8_str(args["pattern"]) or "\x00" in args["pattern"]:
            return False
        if "subdir" in args and (type(args["subdir"]) is not str or not _is_valid_utf8_str(args["subdir"]) or "\x00" in args["subdir"]):
            return False
        if "max_matches" in args and (type(args["max_matches"]) is not int or args["max_matches"] < 1 or args["max_matches"] > 200):
            return False
        return True
    if name == "write_file":
        return (
            set(args) == {"path", "content"}
            and _is_valid_rel_file_arg(args["path"])
            and type(args["content"]) is str
            and _is_valid_utf8_str(args["content"])
        )
    if name == "edit_file":
        return (
            set(args) == {"path", "old_text", "new_text"}
            and _is_valid_rel_file_arg(args["path"])
            and type(args["old_text"]) is str
            and _is_valid_utf8_str(args["old_text"])
            and type(args["new_text"]) is str
            and _is_valid_utf8_str(args["new_text"])
        )
    if name == "run_command":
        return (
            set(args) == {"command"}
            and type(args["command"]) is str
            and bool(args["command"].strip())
            and _is_valid_utf8_str(args["command"])
            and "\x00" not in args["command"]
        )
    return False


def _execute_native_tool(
    name: str,
    arguments: dict[str, Any],
    cwd: Path,
    profile: ModelProfile,
    *,
    cmd_timeout_sec: int = 120,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[], bool] | None = None,
    lease_lost_event: threading.Event | None = None,
    scratch_dir: Path | None = None,
) -> str:
    """Execute one sandboxed workspace tool call for an OpenAI-compatible HTTP model."""
    def _mark_lease_lost() -> str:
        if lease_lost_event is not None:
            lease_lost_event.set()
        return json.dumps({"ok": False, "error": "progress_lease_lost"})

    def _tool_lease_lost() -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if progress_callback is not None:
            try:
                if not progress_callback():
                    return True
            except Exception:
                return True
        if cancel_event is not None and cancel_event.is_set():
            return True
        return False

    try:
        if _tool_lease_lost():
            return _mark_lease_lost()
        root = cwd.resolve()
        sroot = scratch_dir.resolve() if scratch_dir is not None else None
        if name == "list_files":
            base = _resolve_in_cwd(cwd, str(arguments.get("subdir") or "."), scratch_dir=scratch_dir)
            base_anchor = sroot if (sroot is not None and base.is_relative_to(sroot)) else root
            files: list[str] = []
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d != ".git" and not (Path(dirpath) / d).is_symlink()
                )
                for fn in sorted(filenames):
                    p = Path(dirpath) / fn
                    if p.is_symlink():
                        continue
                    try:
                        rp = p.resolve()
                        rel_p = rp.relative_to(base_anchor)
                    except (OSError, ValueError):
                        continue
                    if any(part.casefold() == ".git" for part in rel_p.parts):
                        continue
                    files.append(rel_p.as_posix())
                    if len(files) >= 500:
                        break
                if len(files) >= 500:
                    break
            return json.dumps({"files": files}, ensure_ascii=False)
        if name == "grep_files":
            if not _validate_native_tool_args(name, arguments):
                return json.dumps({"ok": False, "error": "invalid_tool_call: invalid grep_files arguments"})
            base = _resolve_in_cwd(cwd, str(arguments.get("subdir") or "."), scratch_dir=scratch_dir)
            base_anchor = sroot if (sroot is not None and base.is_relative_to(sroot)) else root
            max_m = int(arguments.get("max_matches", 50))
            pat_str = str(arguments["pattern"])
            if len(pat_str) > 500:
                return json.dumps({"ok": False, "error": "invalid_tool_call: grep pattern too long"})
            try:
                rx = re.compile(pat_str)
            except re.error:
                rx = re.compile(re.escape(pat_str))
            skip_dirs = frozenset({".git", "node_modules", ".venv", "__pycache__"})
            matches: list[dict[str, Any]] = []
            files_scanned = 0
            bytes_scanned = 0
            grep_deadline = time.monotonic() + 5.0
            truncated = False
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in skip_dirs and not (Path(dirpath) / d).is_symlink()
                )
                for fn in sorted(filenames):
                    if len(matches) >= max_m:
                        truncated = True
                        break
                    if files_scanned >= 2000 or bytes_scanned >= 20_000_000 or time.monotonic() >= grep_deadline:
                        truncated = True
                        break
                    if _tool_lease_lost():
                        return _mark_lease_lost()
                    p = Path(dirpath) / fn
                    if p.is_symlink():
                        continue
                    try:
                        rp = p.resolve()
                        rel_obj = rp.relative_to(base_anchor)
                    except (OSError, ValueError):
                        continue
                    if any(part.casefold() == ".git" for part in rel_obj.parts):
                        continue
                    try:
                        st = rp.lstat()
                        # Only read regular files so FIFOs/named pipes/sockets/devices cannot block indefinitely.
                        if not stat.S_ISREG(st.st_mode) or st.st_size > 2_000_000:
                            continue
                        raw = rp.read_bytes()
                    except OSError:
                        continue
                    files_scanned += 1
                    bytes_scanned += len(raw)
                    if b"\x00" in raw[:4096]:
                        continue
                    lines = raw.decode("utf-8", errors="replace").splitlines()
                    rel_p = rel_obj.as_posix()
                    for lno, line in enumerate(lines, start=1):
                        if rx.search(line):
                            matches.append({"file": rel_p, "line": lno, "text": line[:300]})
                            if len(matches) >= max_m:
                                truncated = True
                                break
                if truncated:
                    break
            return json.dumps({"matches": matches, "truncated": truncated}, ensure_ascii=False)
        if name == "read_file":
            if not _validate_native_tool_args(name, arguments):
                return json.dumps({"ok": False, "error": "invalid_tool_call: invalid read_file arguments"})
            p = _resolve_in_cwd(cwd, arguments["path"], scratch_dir=scratch_dir)
            if p == root or (sroot is not None and p == sroot) or p.is_dir():
                return json.dumps({"ok": False, "error": f"target is a directory: {arguments['path']}"})
            text = p.read_text(encoding="utf-8", errors="replace")
            sl = arguments.get("start_line")
            el = arguments.get("end_line")
            if sl is not None or el is not None:
                all_lines = text.splitlines()
                start_i = max(1, int(sl or 1))
                end_i = min(len(all_lines), int(el or len(all_lines)))
                snippet = "\n".join(all_lines[start_i - 1 : end_i])[:20_000]
                return json.dumps(
                    {
                        "path": arguments["path"],
                        "start_line": start_i,
                        "end_line": end_i,
                        "total_lines": len(all_lines),
                        "content": snippet,
                    },
                    ensure_ascii=False,
                )
            return text[:20_000]
        if name == "write_file":
            if not _validate_native_tool_args(name, arguments):
                return json.dumps({"ok": False, "error": "invalid_tool_call: invalid write_file arguments"})
            payload_bytes = arguments["content"].encode("utf-8")
            p = _resolve_in_cwd(cwd, arguments["path"], scratch_dir=scratch_dir)
            if p == root or (sroot is not None and p == sroot) or p.is_dir():
                return json.dumps({"ok": False, "error": f"target is a directory: {arguments['path']}"})
            if _tool_lease_lost():
                return _mark_lease_lost()
            p.parent.mkdir(parents=True, exist_ok=True)
            if _tool_lease_lost():
                return _mark_lease_lost()
            p.write_bytes(payload_bytes)
            return json.dumps({"ok": True, "path": arguments["path"]})
        if name == "edit_file":
            if not _validate_native_tool_args(name, arguments):
                return json.dumps({"ok": False, "error": "invalid_tool_call: invalid edit_file arguments"})
            p = _resolve_in_cwd(cwd, arguments["path"], scratch_dir=scratch_dir)
            if p == root or (sroot is not None and p == sroot) or p.is_dir():
                return json.dumps({"ok": False, "error": f"target is a directory: {arguments['path']}"})
            orig = p.read_text(encoding="utf-8")
            old = arguments["old_text"]
            if old not in orig:
                return json.dumps({"ok": False, "error": "old_text not found"})
            updated_bytes = orig.replace(old, arguments["new_text"], 1).encode("utf-8")
            if _tool_lease_lost():
                return _mark_lease_lost()
            p.write_bytes(updated_bytes)
            return json.dumps({"ok": True, "path": arguments["path"]})
        if name == "run_command":
            deadline = time.monotonic() + cmd_timeout_sec
            cmd_env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
            if sroot is not None:
                scratch_home = sroot / ".home"
                scratch_home.mkdir(parents=True, exist_ok=True)
                cmd_env["KAPI_SCRATCH_DIR"] = str(sroot)
                cmd_env["TMPDIR"] = str(sroot)
                cmd_env["HOME"] = str(scratch_home)
            for invocation in worker_commands.commands(str(arguments["command"]), cwd, scratch_dir=sroot):
                if _tool_lease_lost():
                    return _mark_lease_lost()
                try:
                    proc = cli_events.monitored_run(
                        invocation,
                        timeout=max(0, deadline - time.monotonic()),
                        input=None,
                        progress=(
                            (lambda: not _tool_lease_lost())
                            if (cancel_event is not None or progress_callback is not None)
                            else None
                        ),
                        cwd=str(cwd),
                        env=cmd_env,
                    )
                except cli_events.LostLease:
                    return _mark_lease_lost()
                except subprocess.TimeoutExpired as te_cmd:
                    if getattr(te_cmd, "cancelled", False) or _tool_lease_lost():
                        return _mark_lease_lost()
                    return json.dumps({"ok": False, "error": "command timed out"})
                if proc.returncode:
                    break
            return json.dumps({"exit_code": proc.returncode, "stdout": (proc.stdout or "")[-4000:],
                               "stderr": (proc.stderr or "")[-2000:]}, ensure_ascii=False)
        return json.dumps({"ok": False, "error": f"unknown tool: {name}"})
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def _dispatch_openai_compat(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    http_opener: Callable[..., Any],
    system_prompt: str = "",
    max_input_tokens: int = 80_000,
    max_tool_turns: int = 48,
    enable_tools: bool = True,
    max_budget_usd: float | None = None,
    enforce_budget_cap: bool = True,
    progress_callback: Callable[[], bool] | None = None,
    scratch_dir: Path | None = None,
) -> ExecutionResult:
    if not _is_valid_http_url(profile.base_url or ""):
        return ExecutionResult(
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
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=4,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"missing required API key env var: {profile.api_key_env}",
            dispatched=False,
        )
    # Conservative upper bound (1 UTF-8 byte <= 1 token) guarantees prompt cannot exceed 80k tokens
    prompt_bytes = len(system_prompt.encode("utf-8", errors="replace")) + len(
        prompt.encode("utf-8", errors="replace")
    )
    if prompt_bytes > max_input_tokens:
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=2,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"prompt exceeds conservative max_input_tokens bound ({prompt_bytes} bytes > {max_input_tokens})",
            dispatched=False,
        )

    url = profile.base_url.rstrip("/") + "/chat/completions"
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    total_in_tok = 0
    total_out_tok = 0
    total_cached_in_tok = 0
    conserv_in_tok = 0
    conserv_out_tok = 0
    extra_known_usd = 0.0
    floor_in_tok = 0
    floor_cached_in_tok = 0
    floor_out_tok = 0
    floor_extra_usd = 0.0
    last_turn_in_tok = 0
    prev_msg_bytes = 0
    all_usage_known = True
    tools_bytes = len(json.dumps(_NATIVE_TOOL_SCHEMAS, ensure_ascii=False).encode("utf-8")) if enable_tools else 0
    final_content = ""
    deadline = time.monotonic() + float(timeout_sec)
    if not enforce_budget_cap:
        budget_cap = -1.0
    elif max_budget_usd is not None:
        raw_cap = float(max_budget_usd)
        budget_cap = raw_cap if math.isfinite(raw_cap) else 0.0
    else:
        budget_cap = estimate_max_reservation_usd(profile, max_input_tokens=max_input_tokens, max_output_tokens=16_000)

    def _known_cost() -> float:
        raw_known = (
            estimate_cost_usd(profile, total_in_tok, total_out_tok, cached_input_tokens=total_cached_in_tok)
            + extra_known_usd
        )
        return max(raw_known, _provable_floor_cost())

    def _provable_floor_cost() -> float:
        return round(
            estimate_cost_usd(
                profile,
                floor_in_tok,
                floor_out_tok,
                cached_input_tokens=floor_cached_in_tok,
            )
            + floor_extra_usd,
            6,
        )

    def _opt_provable_floor() -> float | None:
        return _provable_floor_cost()

    def _http_body_has_generated_output(raw_body: Any) -> bool:
        if not isinstance(raw_body, dict):
            return False
        choice_lists: list[list[Any]] = []
        if isinstance(raw_body.get("choices"), list):
            choice_lists.append(raw_body["choices"])
        raw_dups = raw_body.get("_json_dup_keys")
        if isinstance(raw_dups, dict) and isinstance(raw_dups.get("choices"), list):
            for alt_ch in raw_dups["choices"]:
                if isinstance(alt_ch, list):
                    choice_lists.append(alt_ch)
        non_output_meta_keys = frozenset({"role", "name", "_json_dup_keys", "_json_dup_conflict"})

        def _val_is_nonempty_output(v: Any, depth: int = 0) -> bool:
            if depth > 64:
                return True
            if isinstance(v, str):
                return v != ""
            if isinstance(v, list):
                return len(v) > 0
            if isinstance(v, dict):
                return any(
                    _val_is_nonempty_output(sv, depth + 1) or (type(sv) in (int, float) and sv > 0)
                    for sk, sv in v.items()
                    if not str(sk).startswith("_json_dup")
                )
            return False

        non_choice_meta_keys = frozenset(
            {
                "index",
                "finish_reason",
                "stop_reason",
                "native_finish_reason",
                "message",
                "delta",
                "_json_dup_keys",
                "_json_dup_conflict",
            }
        )
        for ch_list in choice_lists:
            for ch in ch_list:
                if not isinstance(ch, dict):
                    continue
                for ck, cv in ch.items():
                    if ck in non_choice_meta_keys or str(ck).startswith("_json_dup"):
                        continue
                    if _val_is_nonempty_output(cv):
                        return True
                ch_dups = ch.get("_json_dup_keys")
                if isinstance(ch_dups, dict):
                    for dup_ck, dup_cvals in ch_dups.items():
                        if dup_ck in non_choice_meta_keys or not isinstance(dup_cvals, list):
                            continue
                        if any(_val_is_nonempty_output(dcv) for dcv in dup_cvals):
                            return True
                msg_objs: list[dict[str, Any]] = []
                for mk in ("message", "delta"):
                    if isinstance(ch.get(mk), dict):
                        msg_objs.append(ch[mk])
                if isinstance(ch_dups, dict):
                    for mk in ("message", "delta"):
                        if isinstance(ch_dups.get(mk), list):
                            msg_objs.extend(m for m in ch_dups[mk] if isinstance(m, dict))
                for msg_d in msg_objs:
                    for out_k, out_v in msg_d.items():
                        if out_k in non_output_meta_keys or str(out_k).startswith("_json_dup"):
                            continue
                        if _val_is_nonempty_output(out_v):
                            return True
                    msg_dups = msg_d.get("_json_dup_keys")
                    if isinstance(msg_dups, dict):
                        for dup_k, dup_vals in msg_dups.items():
                            if dup_k in non_output_meta_keys or not isinstance(dup_vals, list):
                                continue
                            if any(_val_is_nonempty_output(dv) for dv in dup_vals):
                                return True
        return False

    def _record_usage_dict_core(
        usage: dict[str, Any],
        est_in_fallback: int,
        out_fallback: int,
        *,
        has_nonempty_output: bool = False,
    ) -> None:
        nonlocal total_in_tok, total_out_tok, total_cached_in_tok, conserv_in_tok, conserv_out_tok
        nonlocal extra_known_usd, floor_in_tok, floor_cached_in_tok, floor_out_tok, floor_extra_usd
        nonlocal last_turn_in_tok, all_usage_known
        if usage.get("_json_dup_conflict"):
            all_usage_known = False
        has_pt_alias, pt_alias_ok, raw_pt, max_pt = _reconcile_mapping_nonneg_ints(
            usage, ("prompt_tokens", "input_tokens")
        )
        has_ct_alias, ct_alias_ok, raw_ct, max_ct = _reconcile_mapping_nonneg_ints(
            usage, ("completion_tokens", "output_tokens")
        )
        has_tt_key, tt_alias_ok, raw_tt, _max_tt = _reconcile_mapping_nonneg_ints(
            usage, ("total_tokens",)
        )
        pt_ok = has_pt_alias and pt_alias_ok
        ct_ok = has_ct_alias and ct_alias_ok
        tt_ok = has_tt_key and tt_alias_ok
        tt_floor = raw_tt if has_tt_key else 0
        has_tt_floor = tt_ok or (tt_floor > 0)
        if (has_pt_alias and not pt_alias_ok) or (has_ct_alias and not ct_alias_ok) or (
            has_tt_key and not tt_ok
        ):
            all_usage_known = False
        has_add_read, add_read_ok_raw, add_read, _ = _reconcile_mapping_nonneg_ints(
            usage, ("cache_read_input_tokens",)
        )
        add_read_ok = (not has_add_read) or add_read_ok_raw
        has_add_create, add_create_ok_raw, add_create, _ = _reconcile_mapping_nonneg_ints(
            usage, ("cache_creation_input_tokens",)
        )
        add_create_ok = (not has_add_create) or add_create_ok_raw
        has_any_add_key = has_add_read or has_add_create
        add_total = add_read + add_create
        has_active_or_bad_add = (not add_read_ok) or (not add_create_ok) or (add_total > 0)
        if not has_active_or_bad_add:
            if not has_pt_alias and ct_ok and tt_ok and raw_tt >= raw_ct:
                raw_pt = raw_tt - raw_ct
                max_pt = raw_pt
                pt_ok = True
            if not has_ct_alias and pt_ok and tt_ok and raw_tt >= raw_pt:
                raw_ct = raw_tt - raw_pt
                max_ct = raw_ct
                ct_ok = True
        has_pt_floor = pt_ok or (has_pt_alias and raw_pt > 0)
        has_ct_floor = ct_ok or (has_ct_alias and raw_ct > 0)
        has_incl_cache, incl_cache_ok, incl_cached, det_in_tok, all_in_max = _reconcile_inclusive_cached_tokens(
            usage, max_in_tokens=(raw_pt if has_pt_floor else 0), has_in_floor=has_pt_floor
        )
        if has_incl_cache and not incl_cache_ok:
            all_usage_known = False
            if all_in_max > max_pt:
                max_pt = all_in_max
            if det_in_tok > (raw_pt if has_pt_floor else 0):
                raw_pt = det_in_tok
                max_pt = max(max_pt, det_in_tok)
                has_pt_floor = True
                pt_ok = False
        has_out_det, out_det_ok, det_out_tok = _reconcile_inclusive_output_details(
            usage,
            max_out_tokens=(raw_ct if has_ct_floor else 0),
            include_top_reasoning=True,
        )
        if has_out_det and not out_det_ok:
            all_usage_known = False
            if det_out_tok > (raw_ct if has_ct_floor else 0):
                raw_ct = det_out_tok
                max_ct = max(max_ct, det_out_tok)
                has_ct_floor = True
                ct_ok = False
        if has_active_or_bad_add:
            all_usage_known = False
        # Reject impossible all-zero usage on non-empty paid turns (after inference; only when total_tokens and additive cache are absent or 0)
        if (
            est_in_fallback > 0
            and add_total == 0
            and profile_is_paid(profile)
            and ((pt_ok and ct_ok and raw_pt == 0 and raw_ct == 0 and (not tt_ok or raw_tt == 0)) or (not has_pt_floor and not has_ct_floor and tt_ok and raw_tt == 0))
        ):
            all_usage_known = False
            last_turn_in_tok = est_in_fallback
            conserv_in_tok += est_in_fallback
            conserv_out_tok += out_fallback
            return
        min_in_evidence = max(raw_pt if has_pt_floor else 0, add_total)
        comp_sum = min_in_evidence + (raw_ct if has_ct_floor else 0)
        contradicted_small_total = bool((has_pt_floor or has_ct_floor or add_total > 0) and tt_ok and raw_tt < comp_sum)
        if contradicted_small_total:
            all_usage_known = False
        turn_floor_in = 0
        turn_floor_cached = 0
        turn_floor_out = 0
        turn_floor_add_usd = 0.0
        pt_used_raw = False
        ct_used_raw = False
        if has_pt_floor:
            if incl_cache_ok and not has_active_or_bad_add:
                total_cached_in_tok += incl_cached
            elif _max_input_usd_per_1m(profile) > profile.input_usd_per_1m:
                total_cached_in_tok += raw_pt
            if raw_pt == 0 and add_total == 0 and est_in_fallback > 0 and _max_input_usd_per_1m(profile) > 0:
                all_usage_known = False
                last_turn_in_tok = est_in_fallback
                conserv_in_tok += est_in_fallback
            else:
                pt_used_raw = True
                upper_pt = raw_pt if pt_ok else max(est_in_fallback, max_pt)
                last_turn_in_tok = upper_pt + add_total
                total_in_tok += raw_pt
                conserv_in_tok += upper_pt + add_total
                turn_floor_in = raw_pt
                if incl_cache_ok and not has_active_or_bad_add:
                    turn_floor_cached = incl_cached
                elif (has_incl_cache or has_active_or_bad_add or not pt_ok) and _min_input_usd_per_1m(profile) < profile.input_usd_per_1m:
                    turn_floor_cached = raw_pt
            if add_total > 0:
                extra_known_usd += (_clamp_nonneg_tok_int(add_total) / 1_000_000.0) * _max_input_usd_per_1m(profile)
                unaccounted_add = (
                    _MAX_SAFE_TOKEN_INT
                    if add_total >= _MAX_SAFE_TOKEN_INT
                    else max(0, add_total - raw_pt)
                )
                eff_add_rate = (
                    _min_positive_paid_rate(profile)
                    if (unaccounted_add >= _MAX_SAFE_TOKEN_INT and _min_input_usd_per_1m(profile) <= 0.0 and profile_is_paid(profile))
                    else _min_input_usd_per_1m(profile)
                )
                turn_floor_add_usd = (_clamp_nonneg_tok_int(unaccounted_add) / 1_000_000.0) * eff_add_rate
        elif not has_ct_floor and has_tt_floor:
            all_usage_known = False
            eff_tt = _clamp_nonneg_tok_int(max(tt_floor, max_pt + max_ct, add_total))
            last_turn_in_tok = eff_tt
            max_rate = max(_max_input_usd_per_1m(profile), profile.output_usd_per_1m)
            min_rate = min(_min_input_usd_per_1m(profile), profile.output_usd_per_1m)
            extra_known_usd += (eff_tt / 1_000_000.0) * max_rate
            tt_or_add = max(tt_floor, add_total)
            eff_tt_floor_rate = (
                _min_positive_paid_rate(profile)
                if (tt_or_add >= _MAX_SAFE_TOKEN_INT and min_rate <= 0.0 and profile_is_paid(profile))
                else min_rate
            )
            turn_floor_add_usd = (_clamp_nonneg_tok_int(tt_or_add) / 1_000_000.0) * eff_tt_floor_rate
            if profile.output_usd_per_1m >= _max_input_usd_per_1m(profile):
                conserv_out_tok += eff_tt
            else:
                conserv_in_tok += eff_tt
        else:
            all_usage_known = False
            eff_est_in = _clamp_nonneg_tok_int(max(est_in_fallback, max_pt, add_total))
            last_turn_in_tok = eff_est_in
            conserv_in_tok += eff_est_in
            if add_total > 0:
                extra_known_usd += (_clamp_nonneg_tok_int(add_total) / 1_000_000.0) * _max_input_usd_per_1m(profile)
                eff_add_only_rate = (
                    _min_positive_paid_rate(profile)
                    if (add_total >= _MAX_SAFE_TOKEN_INT and _min_input_usd_per_1m(profile) <= 0.0 and profile_is_paid(profile))
                    else _min_input_usd_per_1m(profile)
                )
                turn_floor_add_usd = (_clamp_nonneg_tok_int(add_total) / 1_000_000.0) * eff_add_only_rate
        if has_ct_floor:
            if (
                raw_ct == 0
                and profile_is_paid(profile)
                and (
                    (not has_pt_floor and add_total == 0 and _max_input_usd_per_1m(profile) > 0)
                    or (has_nonempty_output and profile.output_usd_per_1m > 0)
                )
            ):
                all_usage_known = False
                conserv_out_tok += max(out_fallback, max_ct)
            else:
                ct_used_raw = True
                total_out_tok += raw_ct
                conserv_out_tok += raw_ct if ct_ok else max(out_fallback, max_ct)
                turn_floor_out = raw_ct
        elif not (not has_pt_floor and has_tt_floor):
            all_usage_known = False
            conserv_out_tok += max(out_fallback, max_ct)
        base_http_comp_floor = estimate_cost_usd(
            profile,
            turn_floor_in,
            turn_floor_out,
            cached_input_tokens=turn_floor_cached,
        )
        comp_floor_usd = base_http_comp_floor + turn_floor_add_usd
        has_oversized_http_comp = (
            turn_floor_in >= _MAX_SAFE_TOKEN_INT
            or turn_floor_out >= _MAX_SAFE_TOKEN_INT
            or add_total >= _MAX_SAFE_TOKEN_INT
        )
        if has_oversized_http_comp and profile_is_paid(profile):
            min_http_ovf = (_MAX_SAFE_TOKEN_INT / 1_000_000.0) * _min_positive_paid_rate(profile)
            if comp_floor_usd < min_http_ovf:
                comp_floor_usd = min_http_ovf
        if contradicted_small_total:
            min_rate = min(_min_input_usd_per_1m(profile), profile.output_usd_per_1m)
            preserve_http_comp_floor = has_oversized_http_comp or bool(usage.get("_json_dup_conflict"))
            floor_extra_usd += (
                comp_floor_usd
                if preserve_http_comp_floor
                else min(comp_floor_usd, (_clamp_nonneg_tok_int(tt_floor) / 1_000_000.0) * min_rate)
            )
        else:
            floor_in_tok += turn_floor_in
            floor_cached_in_tok += turn_floor_cached
            floor_out_tok += turn_floor_out
            floor_extra_usd += max(turn_floor_add_usd, comp_floor_usd - base_http_comp_floor)
        tt_overflow = has_tt_floor and tt_floor >= _MAX_SAFE_TOKEN_INT
        if (has_pt_floor or has_ct_floor) and has_tt_floor and (tt_overflow or tt_floor > comp_sum):
            all_usage_known = False
            floor_residual_tok = (
                _MAX_SAFE_TOKEN_INT
                if tt_overflow
                else _clamp_nonneg_tok_int(max(0, tt_floor - comp_sum))
            )
            known_accounted_tok = (raw_pt if has_pt_floor else 0) + add_total + (raw_ct if has_ct_floor else 0)
            known_residual_tok = (
                _MAX_SAFE_TOKEN_INT
                if tt_overflow
                else _clamp_nonneg_tok_int(max(0, tt_floor - known_accounted_tok))
            )
            max_rate = max(_max_input_usd_per_1m(profile), profile.output_usd_per_1m)
            min_rate = min(_min_input_usd_per_1m(profile), profile.output_usd_per_1m)
            eff_resid_min_rate = (
                _min_positive_paid_rate(profile)
                if (floor_residual_tok >= _MAX_SAFE_TOKEN_INT and min_rate <= 0.0 and profile_is_paid(profile))
                else min_rate
            )
            extra_known_usd += (known_residual_tok / 1_000_000.0) * max_rate
            floor_extra_usd += (floor_residual_tok / 1_000_000.0) * eff_resid_min_rate
            conserv_residual_tok = max(
                0,
                known_residual_tok
                - (0 if ct_used_raw else max(out_fallback, max_ct))
                - (0 if (pt_used_raw or add_total > 0) else max(est_in_fallback, max_pt)),
            )
            if profile.output_usd_per_1m >= _max_input_usd_per_1m(profile):
                conserv_out_tok += conserv_residual_tok
            else:
                conserv_in_tok += conserv_residual_tok

    def _record_usage_dict(
        usage: dict[str, Any],
        est_in_fallback: int,
        out_fallback: int,
        *,
        alt_usages: list[Any] | None = None,
        has_nonempty_output: bool = False,
    ) -> None:
        nonlocal total_in_tok, total_out_tok, total_cached_in_tok, conserv_in_tok, conserv_out_tok
        nonlocal extra_known_usd, floor_in_tok, floor_cached_in_tok, floor_out_tok, floor_extra_usd
        nonlocal last_turn_in_tok, all_usage_known
        dict_alts = [u for u in (alt_usages or ()) if isinstance(u, dict)]
        if len(dict_alts) < 2:
            _record_usage_dict_core(
                usage,
                est_in_fallback,
                out_fallback,
                has_nonempty_output=has_nonempty_output,
            )
            return
        snap0 = (
            total_in_tok,
            total_out_tok,
            total_cached_in_tok,
            conserv_in_tok,
            conserv_out_tok,
            extra_known_usd,
            floor_in_tok,
            floor_cached_in_tok,
            floor_out_tok,
            floor_extra_usd,
            last_turn_in_tok,
            all_usage_known,
        )
        k0 = _known_cost()
        f0 = _provable_floor_cost()
        _record_usage_dict_core(
            usage,
            est_in_fallback,
            out_fallback,
            has_nonempty_output=has_nonempty_output,
        )
        snap_merged = (
            total_in_tok,
            total_out_tok,
            total_cached_in_tok,
            conserv_in_tok,
            conserv_out_tok,
            extra_known_usd,
            floor_in_tok,
            floor_cached_in_tok,
            floor_out_tok,
            floor_extra_usd,
            last_turn_in_tok,
            False,
        )
        max_dk = _known_cost() - k0
        max_df = _provable_floor_cost() - f0
        for u_alt in dict_alts:
            (
                total_in_tok,
                total_out_tok,
                total_cached_in_tok,
                conserv_in_tok,
                conserv_out_tok,
                extra_known_usd,
                floor_in_tok,
                floor_cached_in_tok,
                floor_out_tok,
                floor_extra_usd,
                last_turn_in_tok,
                all_usage_known,
            ) = snap0
            _record_usage_dict_core(
                u_alt,
                est_in_fallback,
                out_fallback,
                has_nonempty_output=has_nonempty_output,
            )
            max_dk = max(max_dk, _known_cost() - k0)
            max_df = max(max_df, _provable_floor_cost() - f0)
        (
            total_in_tok,
            total_out_tok,
            total_cached_in_tok,
            conserv_in_tok,
            conserv_out_tok,
            extra_known_usd,
            floor_in_tok,
            floor_cached_in_tok,
            floor_out_tok,
            floor_extra_usd,
            last_turn_in_tok,
            all_usage_known,
        ) = snap_merged
        merged_dk = _known_cost() - k0
        merged_df = _provable_floor_cost() - f0
        if max_dk > merged_dk + 1e-12:
            extra_known_usd += max_dk - merged_dk
        if max_df > merged_df + 1e-12:
            floor_extra_usd += max_df - merged_df

    def _accrued_cost() -> float | None:
        known = _known_cost()
        if profile_is_paid(profile) and budget_cap >= 0 and known > budget_cap + 1e-9:
            return known
        if not all_usage_known:
            return None
        return known

    def _http_usage_source(*, dispatched: bool = True) -> Any:
        if not dispatched:
            return ""
        return _OMITTED_EXEC_USAGE_SOURCE if all_usage_known else "reserved"

    def _http_lease_ok() -> bool:
        if progress_callback is None:
            return True
        try:
            return bool(progress_callback())
        except Exception:
            return False

    saw_null_tool_call = False
    for turn_idx in range(max(1, max_tool_turns)):
        if not _http_lease_ok():
            return ExecutionResult(
                ok=False,
                output=final_content,
                usage_source=_http_usage_source(dispatched=turn_idx > 0),
                exit_code=125,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                cached_input_tokens=total_cached_in_tok,
                actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                known_usd=0.0 if turn_idx == 0 else _opt_provable_floor(),
                error="progress_lease_lost",
                dispatched=turn_idx > 0,
            )
        remaining_sec = deadline - time.monotonic()
        if remaining_sec <= 1.0:
            return ExecutionResult(
                ok=False,
                output=final_content,
                usage_source=_http_usage_source(dispatched=turn_idx > 0),
                exit_code=124,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                cached_input_tokens=total_cached_in_tok,
                actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                known_usd=0.0 if turn_idx == 0 else _opt_provable_floor(),
                error=f"dispatch timeout exceeded ({timeout_sec}s)",
                dispatched=turn_idx > 0,
            )

        # Enforce hard per-attempt budget ceiling on EVERY turn (including turn 0)
        turn_max_tokens = 16_000
        msg_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8", errors="replace")) + tools_bytes
        delta_msg_bytes = max(0, msg_bytes - prev_msg_bytes) if turn_idx > 0 else 0
        est_next_in_tok = max(msg_bytes, last_turn_in_tok + delta_msg_bytes)
        prev_msg_bytes = msg_bytes
        if profile_is_paid(profile) and budget_cap >= 0:
            accrued = max(estimate_cost_usd(profile, conserv_in_tok, conserv_out_tok), _known_cost())
            est_in_cost = (est_next_in_tok / 1_000_000.0) * _max_input_usd_per_1m(profile)
            remaining_usd = budget_cap - accrued - est_in_cost
            if budget_cap <= 0 or remaining_usd <= 0:
                if turn_idx == 0 and budget_cap > 0:
                    stop_msg = f"prompt exceeds single-turn budget ceiling ({est_in_cost:.6f} > {budget_cap:.6f} USD)"
                elif turn_idx == 0 or accrued > budget_cap + 1e-9:
                    stop_msg = f"tool loop budget cap reached ({accrued:.6f} / {budget_cap:.6f} USD)"
                else:
                    stop_msg = f"stopped before next turn to stay within budget ({accrued:.6f} / {budget_cap:.6f} USD)"
                return ExecutionResult(
                    ok=False,
                    output=final_content,
                    usage_source=_http_usage_source(dispatched=turn_idx > 0),
                    exit_code=1,
                    provider=profile.name,
                    model=profile.model,
                    input_tokens=total_in_tok,
                    output_tokens=total_out_tok,
                    actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                    known_usd=0.0 if turn_idx == 0 else _opt_provable_floor(),
                    error=stop_msg,
                    dispatched=turn_idx > 0,
                )
            if profile.output_usd_per_1m > 0:
                affordable_out = int((remaining_usd / profile.output_usd_per_1m) * 1_000_000)
                if affordable_out < 128:
                    if turn_idx == 0 and budget_cap > 0:
                        stop_msg = f"prompt leaves insufficient output headroom ({remaining_usd:.6f} / {budget_cap:.6f} USD)"
                    elif turn_idx == 0 or accrued > budget_cap + 1e-9:
                        stop_msg = f"tool loop budget cap reached ({accrued:.6f} / {budget_cap:.6f} USD)"
                    else:
                        stop_msg = f"stopped before next turn to stay within budget ({accrued:.6f} / {budget_cap:.6f} USD)"
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        usage_source=_http_usage_source(dispatched=turn_idx > 0),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                        known_usd=0.0 if turn_idx == 0 else _opt_provable_floor(),
                        error=stop_msg,
                        dispatched=turn_idx > 0,
                    )
                turn_max_tokens = min(16_000, affordable_out)

        payload: dict[str, Any] = {
            "model": profile.model,
            "messages": messages,
            profile.max_tokens_param: turn_max_tokens,
        }
        if profile.temperature is not None:
            payload["temperature"] = profile.temperature
        if enable_tools:
            payload["tools"] = _NATIVE_TOOL_SCHEMAS

        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        fetch_box: dict[str, Any] = {"chunks": []}
        fetch_done = threading.Event()

        def _read_resp_into_chunks(resp: Any) -> bytes:
            chunks: list[bytes] = fetch_box["chunks"]
            total_bytes = sum(len(c) for c in chunks)
            inner_resp = getattr(resp, "fp", None) if isinstance(resp, urllib.error.HTTPError) else resp
            sock_holder = inner_resp if inner_resp is not None else resp
            raw_sock = getattr(getattr(getattr(sock_holder, "fp", None), "raw", None), "_sock", None)
            if raw_sock is None:
                raw_sock = getattr(getattr(sock_holder, "raw", None), "_sock", None)
            if isinstance(resp, urllib.error.HTTPError):
                fp = getattr(resp, "fp", None)
                raw_read1 = getattr(fp, "read1", None) if (fp is not None and "read" not in type(resp).__dict__) else None
            else:
                raw_read1 = getattr(resp, "read1", None)
            read_fn = raw_read1 or resp.read
            timer: threading.Timer | None = None
            if raw_sock is not None and hasattr(raw_sock, "shutdown"):
                def _abort_sock(s: Any = raw_sock) -> None:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                timer = threading.Timer(max(0.1, deadline - time.monotonic()), _abort_sock)
                timer.daemon = True
                timer.start()
            try:
                try:
                    while True:
                        rem_read = deadline - time.monotonic()
                        if rem_read <= 0:
                            raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
                        if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                            try:
                                raw_sock.settimeout(max(0.25, rem_read))
                            except OSError:
                                pass
                        chunk = read_fn(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > 2_000_000:
                            raise OSError("response body exceeded 2MB safety cap")
                except (TypeError, AttributeError):
                    try:
                        data = resp.read()
                    except http.client.IncompleteRead as ir:
                        if ir.partial and total_bytes < 2_000_000:
                            chunks.append(ir.partial[: max(0, 2_000_000 - total_bytes)])
                        raise
                    if isinstance(data, (bytes, bytearray)) and data and total_bytes < 2_000_000:
                        chunks.append(bytes(data)[: max(0, 2_000_000 - total_bytes)])
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
                except http.client.IncompleteRead as ir:
                    if ir.partial and total_bytes < 2_000_000:
                        chunks.append(ir.partial[: max(0, 2_000_000 - total_bytes)])
                    raise
            finally:
                if timer is not None:
                    timer.cancel()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
            return b"".join(chunks)

        def _fetch_body() -> Any:
            with http_opener(req, timeout=max(1.0, remaining_sec)) as resp:
                raw = _read_resp_into_chunks(resp)
                return cli_events.loads_billing_json(raw.decode("utf-8"))

        def _fetch_worker() -> None:
            try:
                fetch_box["body"] = _fetch_body()
            except urllib.error.HTTPError as exc:
                try:
                    fetch_box["err_raw"] = _read_resp_into_chunks(exc)
                except Exception:
                    fetch_box["err_read_failed"] = True
                fetch_box["exc"] = exc
            except Exception as exc:
                fetch_box["exc"] = exc
            finally:
                fetch_done.set()

        t_http = threading.Thread(target=_fetch_worker, daemon=True)
        t_http.start()
        try:
            if not fetch_done.wait(timeout=max(0.1, deadline - time.monotonic())):
                raise TimeoutError(f"http request deadline exceeded ({timeout_sec}s)")
            if "exc" in fetch_box:
                raise fetch_box["exc"]
            body = fetch_box["body"]
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
            ValueError,
            RecursionError,
        ) as exc:
            err_raw = fetch_box.get("err_raw")
            if not err_raw:
                partial_chunks = list(fetch_box.get("chunks") or ())
                if partial_chunks:
                    err_raw = b"".join(partial_chunks)[:2_000_000]
            err_drift = False
            err_model = profile.model
            err_body_dict: dict[str, Any] | None = None
            err_body_has_output = False
            err_json_parse_failed = bool(fetch_box.get("err_read_failed"))
            if err_json_parse_failed:
                all_usage_known = False
            def _has_top_level_gen_payload(raw_b: Any) -> bool:
                if not isinstance(raw_b, dict):
                    return False
                if _http_body_has_generated_output(raw_b):
                    return True
                dups_b = raw_b.get("_json_dup_keys") if isinstance(raw_b.get("_json_dup_keys"), dict) else {}
                for gk in ("output_text", "output", "content", "candidates", "completion", "text"):
                    vals = [raw_b.get(gk)]
                    if gk in dups_b and isinstance(dups_b[gk], list):
                        vals.extend(dups_b[gk])
                    for v in vals:
                        if isinstance(v, str) and v != "":
                            return True
                        if isinstance(v, (list, dict)) and len(v) > 0:
                            return True
                return False

            if isinstance(err_raw, (bytes, bytearray)) and err_raw:
                try:
                    err_body = cli_events.loads_billing_json(err_raw.decode("utf-8", errors="replace"))
                    if isinstance(err_body, dict):
                        err_body_dict = err_body
                        err_body_has_output = _has_top_level_gen_payload(err_body)
                        if err_body_has_output:
                            all_usage_known = False
                        if err_body.get("_json_dup_conflict"):
                            all_usage_known = False
                        err_dups = err_body.get("_json_dup_keys")
                        if isinstance(err_body.get("usage"), dict):
                            _record_usage_dict(
                                err_body["usage"],
                                est_next_in_tok,
                                turn_max_tokens,
                                alt_usages=err_dups.get("usage") if isinstance(err_dups, dict) else None,
                                has_nonempty_output=err_body_has_output,
                            )
                        err_models: list[str] = []
                        if isinstance(err_body.get("model"), str) and err_body["model"].strip():
                            err_models.append(err_body["model"])
                        if isinstance(err_dups, dict) and "model" in err_dups:
                            err_models.extend(m for m in err_dups["model"] if isinstance(m, str) and m.strip())
                        for em in err_models:
                            if not _model_matches(profile, em):
                                err_drift = True
                                err_model = em
                                break
                except Exception:
                    err_json_parse_failed = True
                    all_usage_known = False
            known_err_cost = _known_cost()
            provable_err_floor = _opt_provable_floor()
            err_over_cap = (
                profile_is_paid(profile)
                and budget_cap >= 0
                and known_err_cost > budget_cap + 1e-9
            )
            is_http_error = isinstance(exc, urllib.error.HTTPError)
            http_status_code = getattr(exc, "code", None) if is_http_error else None
            http_auth_map = {
                401: "auth_required",
                403: "permission_denied",
                402: "quota_or_rate_limit",
                429: "quota_or_rate_limit",
            }
            http_auth_code = http_auth_map.get(http_status_code, "")
            if (
                not http_auth_code
                and is_http_error
                and isinstance(err_body_dict, dict)
                and not err_body_has_output
                and isinstance(err_body_dict.get("error"), (dict, str))
            ):
                err_field = err_body_dict.get("error")
                err_txt = (
                    " ".join(
                        str(err_field.get(k) or "")
                        for k in ("code", "type", "message")
                        if err_field.get(k)
                    )
                    if isinstance(err_field, dict)
                    else str(err_field)
                )
                raw_auth = cli_events.classify_provider_failure_text(err_txt[:1000])
                if raw_auth in ("auth_required", "permission_denied", "quota_or_rate_limit", "model_unavailable"):
                    http_auth_code = raw_auth
            pre_inf_http_auth = bool(
                http_auth_code
                and is_http_error
                and not err_json_parse_failed
                and not err_body_has_output
                and turn_idx == 0
                and total_in_tok == 0
                and total_out_tok == 0
                and total_cached_in_tok == 0
                and known_err_cost == 0.0
                and (provable_err_floor or 0.0) == 0.0
                and all_usage_known
                and not err_drift
                and not err_over_cap
            )
            return ExecutionResult(
                ok=False,
                output="",
                usage_source=(
                    "zero_token_auth_error"
                    if pre_inf_http_auth
                    else (_http_usage_source() if err_over_cap else "reserved")
                ),
                exit_code=1,
                provider=profile.name,
                model=err_model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=0.0 if pre_inf_http_auth else (_accrued_cost() if err_over_cap else None),
                known_usd=0.0 if pre_inf_http_auth else provable_err_floor,
                identity_drift=err_drift,
                provider_failure_code=http_auth_code,
                pre_inference_auth_failure=pre_inf_http_auth,
                error=f"http dispatch failed: {type(exc).__name__} {getattr(exc, 'code', '')}".strip(),
            )

        # Parse usage FIRST (even on malformed choices/message/non-dict JSON) so billable tokens are never discarded
        turn_has_nonempty_output = _http_body_has_generated_output(body)
        top_dups_for_usage = (
            body.get("_json_dup_keys")
            if (isinstance(body, dict) and isinstance(body.get("_json_dup_keys"), dict))
            else {}
        )
        if (
            "usage" in top_dups_for_usage
            or "model" in top_dups_for_usage
            or (
                isinstance(body, dict)
                and isinstance(body.get("usage"), dict)
                and bool(body["usage"].get("_json_dup_conflict"))
            )
        ):
            all_usage_known = False
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            body_dup_usages = (
                body["_json_dup_keys"].get("usage")
                if (isinstance(body.get("_json_dup_keys"), dict) and isinstance(body["_json_dup_keys"].get("usage"), list))
                else None
            )
            _record_usage_dict(
                body["usage"],
                est_next_in_tok,
                turn_max_tokens,
                alt_usages=body_dup_usages,
                has_nonempty_output=turn_has_nonempty_output,
            )
        else:
            all_usage_known = False
            last_turn_in_tok = est_next_in_tok
            conserv_in_tok += est_next_in_tok
            conserv_out_tok += turn_max_tokens

        body_models: list[str] = []
        if isinstance(body, dict):
            if isinstance(body.get("model"), str):
                body_models.append(body["model"])
            body_dups = body.get("_json_dup_keys")
            if isinstance(body_dups, dict) and "model" in body_dups:
                body_models.extend(m for m in body_dups["model"] if isinstance(m, str))
        drifted_body_model = next((bm for bm in body_models if not _model_matches(profile, bm)), None)
        if drifted_body_model is not None:
            return ExecutionResult(
                False,
                "",
                1,
                profile.name,
                drifted_body_model,
                total_in_tok,
                total_out_tok,
                _accrued_cost(),
                identity_drift=True,
                usage_source=_http_usage_source(),
                known_usd=_opt_provable_floor(),
            )
        # Enforce hard per-attempt budget cap IMMEDIATELY after usage update (before schema/tools!)
        known_cost_now = _known_cost()
        provable_floor_now = _opt_provable_floor()
        if (
            profile_is_paid(profile)
            and budget_cap >= 0
            and known_cost_now > budget_cap + 1e-9
        ):
            return ExecutionResult(
                ok=False,
                output=final_content,
                usage_source=_http_usage_source(),
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=known_cost_now,
                known_usd=provable_floor_now,
                error=f"tool loop budget cap exceeded ({known_cost_now:.6f} > {budget_cap:.6f} USD)",
            )

        def _dup_key_map(obj: Any) -> dict[str, list[Any]]:
            dups = obj.get("_json_dup_keys") if isinstance(obj, dict) else None
            return dups if isinstance(dups, dict) else {}

        def _reject_dup_json_object_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            seen_k: set[str] = set()
            for k, _ in pairs:
                if k in seen_k:
                    raise ValueError("duplicate_json_key")
                seen_k.add(k)
            return dict(pairs)

        def _extract_http_envelope_error(
            container: Any, dups: dict[str, list[Any]]
        ) -> str | None:
            if not isinstance(container, dict):
                return None
            has_explicit_err = (
                ("error" in container and container.get("error") is not None and container.get("error") is not False)
                or ("error" in dups)
                or (
                    "errors" in container
                    and container.get("errors") is not None
                    and (not isinstance(container.get("errors"), (list, dict)) or len(container.get("errors")) > 0)
                )
                or ("errors" in dups)
            )
            flag_err, flag_bad = cli_events.inspect_error_and_status_flags(container, check_nested_type=True)
            if flag_bad and not has_explicit_err:
                return "invalid_response_schema: invalid status or error flag"
            if not has_explicit_err and not flag_err:
                return None
            raw_err_cands = list(dups["error"]) if "error" in dups else (
                [container.get("error")] if "error" in container else []
            )
            raw_errs_seq = list(dups["errors"]) if "errors" in dups else (
                [container.get("errors")] if "errors" in container else []
            )
            for es in raw_errs_seq:
                if isinstance(es, list):
                    raw_err_cands.extend(es)
                elif es is not None and es is not False:
                    raw_err_cands.append(es)
            err_fragments: list[str] = []
            for ec in raw_err_cands:
                if isinstance(ec, dict):
                    for ek in ("code", "status", "type", "message", "error"):
                        ev = ec.get(ek)
                        if ev is not None and ev != "":
                            err_fragments.append(str(ev))
                elif ec is not None and ec is not False and ec != "":
                    err_fragments.append(str(ec))
            struct_txt = cli_events._extract_structured_error_text(container, include_result_fields=False)
            if struct_txt:
                err_fragments.append(struct_txt)
            classified_err = cli_events.classify_provider_failure_text(" ".join(err_fragments))
            if classified_err:
                return classified_err
            if flag_bad:
                return "invalid_response_schema: invalid status or error flag"
            return "provider_unavailable"

        body_dups = _dup_key_map(body)
        top_http_err = _extract_http_envelope_error(body, body_dups)
        if top_http_err is not None:
            env_auth_code = (
                top_http_err
                if top_http_err in ("auth_required", "permission_denied", "quota_or_rate_limit", "model_unavailable")
                else ""
            )
            top_level_gen_out = turn_has_nonempty_output or (
                isinstance(body, dict)
                and any(
                    (isinstance(v, str) and v != "") or (isinstance(v, (list, dict)) and len(v) > 0)
                    for gk in ("output_text", "output", "content", "candidates", "completion", "text")
                    for v in (
                        [body.get(gk)]
                        + (body_dups[gk] if isinstance(body_dups.get(gk), list) else [])
                    )
                )
            )
            pre_inf_env_auth = bool(
                env_auth_code
                and not top_level_gen_out
                and turn_idx == 0
                and total_in_tok == 0
                and total_out_tok == 0
                and total_cached_in_tok == 0
                and _known_cost() == 0.0
                and (provable_floor_now or 0.0) == 0.0
                and all_usage_known
            )
            return ExecutionResult(
                ok=False,
                output="",
                usage_source="zero_token_auth_error" if pre_inf_env_auth else _http_usage_source(),
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=0.0 if pre_inf_env_auth else _accrued_cost(),
                known_usd=0.0 if pre_inf_env_auth else provable_floor_now,
                provider_failure_code=env_auth_code,
                pre_inference_auth_failure=pre_inf_env_auth,
                error=top_http_err,
            )
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("choices"), list)
            or not body["choices"]
            or (
                "choices" in body_dups
                and (
                    _STRICT_HTTP_TOOL_SCHEMA.get()
                    or any(not isinstance(c, list) or not c for c in body_dups["choices"])
                )
            )
        ):
            return ExecutionResult(
                ok=False,
                output="",
                usage_source=_http_usage_source(),
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                known_usd=provable_floor_now,
                error="invalid_response_schema: missing non-empty choices",
            )
        all_choice_lists = [body["choices"], *body_dups.get("choices", [])]
        total_choices_count = sum(len(cl) for cl in all_choice_lists)
        has_dup_choices = "choices" in body_dups
        allowed_tool_names = {s["function"]["name"] for s in _NATIVE_TOOL_SCHEMAS}
        for ch_list in all_choice_lists:
            for ch in ch_list:
                if not isinstance(ch, dict) or not _json_within_max_depth(ch):
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error="invalid_response_schema: missing message object",
                    )
                ch_dups = _dup_key_map(ch)
                choice_http_err = _extract_http_envelope_error(ch, ch_dups)
                if choice_http_err is not None:
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error=choice_http_err,
                    )
                if "finish_reason" in ch_dups:
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error="invalid_response_schema: conflicting finish_reason",
                    )
                raw_fr = ch.get("finish_reason")
                if raw_fr is not None:
                    if type(raw_fr) is not str or not raw_fr.strip():
                        return ExecutionResult(
                            ok=False,
                            output="",
                            usage_source=_http_usage_source(),
                            exit_code=1,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="invalid_response_schema: invalid finish_reason",
                        )
                    if raw_fr.strip().lower() in (
                        "error",
                        "failed",
                        "failure",
                        "cancelled",
                        "canceled",
                        "aborted",
                        "network_error",
                        "timeout",
                        "timed_out",
                    ):
                        return ExecutionResult(
                            ok=False,
                            output="",
                            usage_source=_http_usage_source(),
                            exit_code=1,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="provider_unavailable",
                        )
                ch_msg = ch.get("message") if "message" not in ch_dups else None
                if (
                    not isinstance(ch_msg, dict)
                    or not _json_within_max_depth(ch_msg)
                    or not _is_strict_json_value(
                        {k: v for k, v in ch_msg.items() if k not in ("tool_calls", "_json_dup_keys")}
                    )
                ):
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error="invalid_response_schema: missing message object",
                    )
                ch_msg_dups = _dup_key_map(ch_msg)
                ch_msg_http_err = _extract_http_envelope_error(ch_msg, ch_msg_dups)
                if ch_msg_http_err is not None:
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error=ch_msg_http_err,
                    )
                for dup_k, dup_vals in ch_msg_dups.items():
                    if dup_k != "tool_calls" and not _is_strict_json_value(dup_vals):
                        return ExecutionResult(
                            ok=False,
                            output="",
                            usage_source=_http_usage_source(),
                            exit_code=1,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="invalid_response_schema: invalid duplicate message field",
                        )
                if "role" in ch_msg:
                    ch_role_cands = [ch_msg["role"], *ch_msg_dups.get("role", [])]
                    if not all(type(v) is str and v == "assistant" for v in ch_role_cands):
                        return ExecutionResult(
                            ok=False,
                            output="",
                            usage_source=_http_usage_source(),
                            exit_code=1,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="invalid_response_schema: invalid message.role",
                        )
                elif _STRICT_HTTP_TOOL_SCHEMA.get() or bool(ch_msg.get("tool_calls")):
                    return ExecutionResult(
                        ok=False,
                        output="",
                        usage_source=_http_usage_source(),
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error="invalid_response_schema: missing message.role",
                    )
                if "tool_calls" in ch_msg_dups:
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                ch_tcs = ch_msg.get("tool_calls")
                if ch_tcs is not None and not isinstance(ch_tcs, list):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                if ch_tcs and not enable_tools:
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="tool_free_response_contains_calls", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                if enable_tools and isinstance(ch_tcs, list) and ch_tcs:
                    if "content" in ch_msg:
                        ch_content_cands = [ch_msg["content"], *ch_msg_dups.get("content", [])]
                        if (
                            (_STRICT_HTTP_TOOL_SCHEMA.get() and "content" in ch_msg_dups)
                            or not all(
                                v is None or (type(v) is str and _is_valid_utf8_str(v))
                                for v in ch_content_cands
                            )
                        ):
                            return ExecutionResult(
                                ok=False,
                                output="",
                                usage_source=_http_usage_source(),
                                exit_code=1,
                                provider=profile.name,
                                model=profile.model,
                                input_tokens=total_in_tok,
                                output_tokens=total_out_tok,
                                actual_usd=_accrued_cost(),
                                known_usd=provable_floor_now,
                                error="invalid_response_schema: invalid message.content",
                            )
                    ch_has_non_dict = any(not isinstance(call, dict) for call in ch_tcs)
                    ch_dict_calls = [call for call in ch_tcs if isinstance(call, dict)]
                    if ch_has_non_dict:
                        if (
                            total_choices_count > 1
                            or has_dup_choices
                            or _STRICT_HTTP_TOOL_SCHEMA.get()
                            or ch_dict_calls
                            or any(call is not None for call in ch_tcs)
                            or saw_null_tool_call
                            or max(1, max_tool_turns) <= 1
                        ):
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                    else:
                        if not all(_is_strict_json_value(call) for call in ch_dict_calls):
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                        ch_ids = [call.get("id") for call in ch_dict_calls]
                        if (
                            not all(isinstance(v_id, str) and v_id.strip() and _is_valid_utf8_str(v_id) for v_id in ch_ids)
                            or len(ch_ids) != len(set(ch_ids))
                        ):
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call_id", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                        ch_decoded_batch: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
                        for ch_tc_env in ch_dict_calls:
                            if bool(ch_tc_env.get("_json_dup_conflict")) or bool(_dup_key_map(ch_tc_env)):
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                            if "type" in ch_tc_env and (
                                type(ch_tc_env["type"]) is not str or ch_tc_env["type"] != "function"
                            ):
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                            ch_fn_env = ch_tc_env.get("function")
                            if (
                                not isinstance(ch_fn_env, dict)
                                or bool(ch_fn_env.get("_json_dup_conflict"))
                                or bool(_dup_key_map(ch_fn_env))
                                or not isinstance(ch_fn_env.get("name"), str)
                                or not ch_fn_env["name"].strip()
                                or not _is_valid_utf8_str(ch_fn_env["name"])
                            ):
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                            ch_raw_args = ch_fn_env.get("arguments")
                            if type(ch_raw_args) is dict:
                                ch_parsed_args: Any = (
                                    dict(ch_raw_args)
                                    if (
                                        not ch_raw_args.get("_json_dup_conflict")
                                        and not _dup_key_map(ch_raw_args)
                                        and _is_strict_json_value(ch_raw_args)
                                    )
                                    else None
                                )
                            elif type(ch_raw_args) is str and ch_raw_args.strip():
                                try:
                                    ch_cand_args = json.loads(
                                        ch_raw_args,
                                        parse_constant=_reject_json_constant,
                                        object_pairs_hook=_reject_dup_json_object_keys,
                                    )
                                except (ValueError, TypeError, RecursionError):
                                    ch_cand_args = None
                                ch_parsed_args = (
                                    ch_cand_args
                                    if (type(ch_cand_args) is dict and _is_strict_json_value(ch_cand_args))
                                    else None
                                )
                            else:
                                ch_parsed_args = None
                            if not isinstance(ch_parsed_args, dict):
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                            ch_decoded_batch.append((ch_tc_env, ch_fn_env["name"], ch_parsed_args))
                        for _ch_tc, ch_fn_chk, _ch_args_chk in ch_decoded_batch:
                            if ch_fn_chk not in allowed_tool_names:
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="unsupported_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                        for _ch_tc, ch_fn_chk, ch_args_chk in ch_decoded_batch:
                            if ch_fn_chk in ("read_file", "write_file", "edit_file") and type(ch_args_chk.get("path")) is str:
                                try:
                                    _resolve_in_cwd(cwd, ch_args_chk["path"], scratch_dir=scratch_dir)
                                except (RouterError, ValueError, OSError):
                                    return ExecutionResult(
                                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                        _accrued_cost(), error="tool_scope_rejected", usage_source=_http_usage_source(),
                                        known_usd=provable_floor_now,
                                    )
                            elif ch_fn_chk in ("list_files", "grep_files") and (
                                "subdir" not in ch_args_chk or type(ch_args_chk.get("subdir")) is str
                            ):
                                try:
                                    _resolve_in_cwd(cwd, ch_args_chk.get("subdir") or ".", scratch_dir=scratch_dir)
                                except (RouterError, ValueError, OSError):
                                    return ExecutionResult(
                                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                        _accrued_cost(), error="tool_scope_rejected", usage_source=_http_usage_source(),
                                        known_usd=provable_floor_now,
                                    )
                        for _ch_tc, ch_fn_chk, ch_args_chk in ch_decoded_batch:
                            if not _validate_native_tool_args(ch_fn_chk, ch_args_chk):
                                return ExecutionResult(
                                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                    known_usd=provable_floor_now,
                                )
                        ch_batch_file_targets: set[tuple[str, ...]] = set()
                        ch_batch_parent_dirs: set[tuple[str, ...]] = set()
                        try:
                            ch_root_chk = cwd.resolve()
                            ch_sroot_chk = scratch_dir.resolve() if scratch_dir is not None else None
                            ch_ci_fs = _fs_is_case_insensitive(ch_root_chk)
                            ch_norm_nfc = sys.platform == "darwin" or ch_ci_fs

                            def _ch_rel_norm_key(target_p: Path) -> tuple[str, ...]:
                                if ch_sroot_chk is not None and target_p.is_relative_to(ch_sroot_chk):
                                    ns = "scratch:"
                                    parts = target_p.relative_to(ch_sroot_chk).parts
                                else:
                                    ns = "ws:"
                                    parts = target_p.relative_to(ch_root_chk).parts
                                out_parts: list[str] = [ns]
                                for seg in parts:
                                    s_norm = unicodedata.normalize("NFC", seg) if ch_norm_nfc else seg
                                    out_parts.append(s_norm.casefold() if ch_ci_fs else s_norm)
                                return tuple(out_parts)

                            for _ch_tc, ch_fn_chk, ch_args_chk in ch_decoded_batch:
                                if ch_fn_chk in ("list_files", "grep_files"):
                                    ch_sub_p = _resolve_in_cwd(cwd, ch_args_chk.get("subdir") or ".", scratch_dir=scratch_dir)
                                    _ = ch_sub_p.exists()
                                elif ch_fn_chk in ("read_file", "write_file", "edit_file"):
                                    ch_resolved = _resolve_in_cwd(cwd, ch_args_chk["path"], scratch_dir=scratch_dir)
                                    ch_anchor = (
                                        ch_sroot_chk
                                        if (ch_sroot_chk is not None and ch_resolved.is_relative_to(ch_sroot_chk))
                                        else ch_root_chk
                                    )
                                    if ch_resolved == ch_anchor or ch_resolved.is_dir():
                                        return ExecutionResult(
                                            False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                            _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                            known_usd=provable_floor_now,
                                        )
                                    ch_ancs = [
                                        anc
                                        for anc in ch_resolved.parents
                                        if anc != ch_anchor and anc.is_relative_to(ch_anchor)
                                    ]
                                    if any(anc.exists() and not anc.is_dir() for anc in ch_ancs):
                                        return ExecutionResult(
                                            False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                            _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                            known_usd=provable_floor_now,
                                        )
                                    ch_batch_file_targets.add(_ch_rel_norm_key(ch_resolved))
                                    ch_batch_parent_dirs.update(_ch_rel_norm_key(anc) for anc in ch_ancs)
                        except (RouterError, ValueError, OSError):
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                        if ch_batch_file_targets & ch_batch_parent_dirs:
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                else:
                    ch_plain_cands = [ch_msg.get("content"), *ch_msg_dups.get("content", [])]
                    if (
                        "content" not in ch_msg
                        or (_STRICT_HTTP_TOOL_SCHEMA.get() and "content" in ch_msg_dups)
                        or not all(type(v) is str and _is_valid_utf8_str(v) for v in ch_plain_cands)
                    ):
                        return ExecutionResult(
                            ok=False,
                            output="",
                            usage_source=_http_usage_source(),
                            exit_code=1,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error=(
                                "invalid_response_schema: invalid message.content"
                                if ("content" in ch_msg and any(v is not None for v in ch_plain_cands))
                                else "invalid_response_schema: missing message.content"
                            ),
                        )

        first = body["choices"][0]
        msg = first["message"]
        msg_dups = _dup_key_map(msg)

        tool_calls = msg.get("tool_calls")
        if enable_tools and isinstance(tool_calls, list) and tool_calls:
            has_non_dict_call = any(not isinstance(call, dict) for call in tool_calls)
            dict_calls = [call for call in tool_calls if isinstance(call, dict)]
            if has_non_dict_call:
                if (
                    _STRICT_HTTP_TOOL_SCHEMA.get()
                    or dict_calls
                    or any(call is not None for call in tool_calls)
                    or saw_null_tool_call
                    or max(1, max_tool_turns) <= 1
                ):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                saw_null_tool_call = True
                cleaned_msg = dict(cli_events.strip_billing_dup_meta(msg))
                cleaned_msg.pop("tool_calls", None)
                messages.append(cleaned_msg)
                continue
            if not all(_is_strict_json_value(call) for call in dict_calls):
                return ExecutionResult(
                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                    known_usd=provable_floor_now,
                )
            ids = [call.get("id") for call in dict_calls]
            if (
                not all(isinstance(value, str) and value.strip() and _is_valid_utf8_str(value) for value in ids)
                or len(ids) != len(set(ids))
            ):
                return ExecutionResult(
                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                    _accrued_cost(), error="invalid_tool_call_id", usage_source=_http_usage_source(),
                    known_usd=provable_floor_now,
                )
            allowed_tool_names = {s["function"]["name"] for s in _NATIVE_TOOL_SCHEMAS}
            decoded_batch: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
            for tc_env in dict_calls:
                if bool(tc_env.get("_json_dup_conflict")) or bool(_dup_key_map(tc_env)):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                if "type" in tc_env and (
                    type(tc_env["type"]) is not str or tc_env["type"] != "function"
                ):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                fn_env = tc_env.get("function")
                if (
                    not isinstance(fn_env, dict)
                    or bool(fn_env.get("_json_dup_conflict"))
                    or bool(_dup_key_map(fn_env))
                    or not isinstance(fn_env.get("name"), str)
                    or not fn_env["name"].strip()
                    or not _is_valid_utf8_str(fn_env["name"])
                ):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                raw_env_args = fn_env.get("arguments")
                if type(raw_env_args) is dict:
                    parsed_env_args: Any = (
                        dict(raw_env_args)
                        if (
                            not raw_env_args.get("_json_dup_conflict")
                            and not _dup_key_map(raw_env_args)
                            and _is_strict_json_value(raw_env_args)
                        )
                        else None
                    )
                elif type(raw_env_args) is str and raw_env_args.strip():
                    try:
                        cand_env_args = json.loads(
                            raw_env_args,
                            parse_constant=_reject_json_constant,
                            object_pairs_hook=_reject_dup_json_object_keys,
                        )
                    except (ValueError, TypeError, RecursionError):
                        cand_env_args = None
                    parsed_env_args = (
                        cand_env_args
                        if (type(cand_env_args) is dict and _is_strict_json_value(cand_env_args))
                        else None
                    )
                else:
                    parsed_env_args = None
                if not isinstance(parsed_env_args, dict):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
                decoded_batch.append((tc_env, fn_env["name"], parsed_env_args))
            for _tc_chk, fn_chk, _args_chk in decoded_batch:
                if fn_chk not in allowed_tool_names:
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="unsupported_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
            for _tc_chk, fn_chk, args_chk in decoded_batch:
                if fn_chk in ("read_file", "write_file", "edit_file") and type(args_chk.get("path")) is str:
                    try:
                        _resolve_in_cwd(cwd, args_chk["path"], scratch_dir=scratch_dir)
                    except (RouterError, ValueError, OSError):
                        return ExecutionResult(
                            False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                            _accrued_cost(), error="tool_scope_rejected", usage_source=_http_usage_source(),
                            known_usd=provable_floor_now,
                        )
                elif fn_chk in ("list_files", "grep_files") and ("subdir" not in args_chk or type(args_chk.get("subdir")) is str):
                    try:
                        _resolve_in_cwd(cwd, args_chk.get("subdir") or ".", scratch_dir=scratch_dir)
                    except (RouterError, ValueError, OSError):
                        return ExecutionResult(
                            False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                            _accrued_cost(), error="tool_scope_rejected", usage_source=_http_usage_source(),
                            known_usd=provable_floor_now,
                        )
            for _tc_chk, fn_chk, args_chk in decoded_batch:
                if not _validate_native_tool_args(fn_chk, args_chk):
                    return ExecutionResult(
                        False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                        _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                        known_usd=provable_floor_now,
                    )
            batch_file_targets: set[tuple[str, ...]] = set()
            batch_parent_dirs: set[tuple[str, ...]] = set()
            try:
                root_chk = cwd.resolve()
                sroot_chk = scratch_dir.resolve() if scratch_dir is not None else None
                ci_fs = _fs_is_case_insensitive(root_chk)
                norm_nfc = sys.platform == "darwin" or ci_fs

                def _rel_norm_key(target_p: Path) -> tuple[str, ...]:
                    if sroot_chk is not None and target_p.is_relative_to(sroot_chk):
                        ns = "scratch:"
                        parts = target_p.relative_to(sroot_chk).parts
                    else:
                        ns = "ws:"
                        parts = target_p.relative_to(root_chk).parts
                    out_parts: list[str] = [ns]
                    for seg in parts:
                        s_norm = unicodedata.normalize("NFC", seg) if norm_nfc else seg
                        out_parts.append(s_norm.casefold() if ci_fs else s_norm)
                    return tuple(out_parts)

                for _tc_chk, fn_chk, args_chk in decoded_batch:
                    if fn_chk in ("list_files", "grep_files"):
                        sub_p = _resolve_in_cwd(cwd, args_chk.get("subdir") or ".", scratch_dir=scratch_dir)
                        _ = sub_p.exists()
                    elif fn_chk in ("read_file", "write_file", "edit_file"):
                        resolved_chk = _resolve_in_cwd(cwd, args_chk["path"], scratch_dir=scratch_dir)
                        anchor_chk = (
                            sroot_chk
                            if (sroot_chk is not None and resolved_chk.is_relative_to(sroot_chk))
                            else root_chk
                        )
                        if resolved_chk == anchor_chk or resolved_chk.is_dir():
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                        ancs = [
                            anc
                            for anc in resolved_chk.parents
                            if anc != anchor_chk and anc.is_relative_to(anchor_chk)
                        ]
                        if any(anc.exists() and not anc.is_dir() for anc in ancs):
                            return ExecutionResult(
                                False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                                known_usd=provable_floor_now,
                            )
                        batch_file_targets.add(_rel_norm_key(resolved_chk))
                        batch_parent_dirs.update(_rel_norm_key(anc) for anc in ancs)
            except (RouterError, ValueError, OSError):
                return ExecutionResult(
                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                    known_usd=provable_floor_now,
                )
            if batch_file_targets & batch_parent_dirs:
                return ExecutionResult(
                    False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                    _accrued_cost(), error="invalid_tool_call", usage_source=_http_usage_source(),
                    known_usd=provable_floor_now,
                )
            messages.append(cli_events.strip_billing_dup_meta(msg))
            for tc, fn_name, parsed_args in decoded_batch:
                if not _http_lease_ok():
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        usage_source=_http_usage_source(),
                        exit_code=125,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        cached_input_tokens=total_cached_in_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error="progress_lease_lost",
                    )
                rem_tool_sec = deadline - time.monotonic()
                if rem_tool_sec <= 1.0:
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        usage_source=_http_usage_source(),
                        exit_code=124,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        known_usd=provable_floor_now,
                        error=f"dispatch timeout exceeded ({timeout_sec}s)",
                    )
                cmd_rem = int(min(120.0, rem_tool_sec))
                if fn_name in ("read_file", "write_file", "edit_file", "list_files", "grep_files"):
                    key = "subdir" if fn_name in ("list_files", "grep_files") else "path"
                    try:
                        _resolve_in_cwd(cwd, str(parsed_args.get(key, ".")), scratch_dir=scratch_dir)
                    except (RouterError, ValueError, OSError):
                        return ExecutionResult(
                            False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                            _accrued_cost(), error="tool_scope_rejected", usage_source=_http_usage_source(),
                            known_usd=provable_floor_now,
                        )
                tool_lease_lost_ev = threading.Event()
                if fn_name in ("write_file", "edit_file", "run_command"):
                    tool_out = _execute_native_tool(
                        fn_name,
                        parsed_args,
                        cwd,
                        profile,
                        cmd_timeout_sec=cmd_rem,
                        progress_callback=_http_lease_ok if progress_callback is not None else None,
                        lease_lost_event=tool_lease_lost_ev,
                        scratch_dir=scratch_dir,
                    )
                    if tool_lease_lost_ev.is_set():
                        return ExecutionResult(
                            ok=False,
                            output=final_content,
                            usage_source=_http_usage_source(),
                            exit_code=125,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            cached_input_tokens=total_cached_in_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="progress_lease_lost",
                        )
                else:
                    tool_box: dict[str, Any] = {}
                    tool_done = threading.Event()
                    tool_cancel = threading.Event()

                    def _run_tool(
                        _n: str = fn_name,
                        _a: dict[str, Any] = parsed_args,
                        _t: int = cmd_rem,
                        _c: threading.Event = tool_cancel,
                        _ll: threading.Event = tool_lease_lost_ev,
                    ) -> None:
                        try:
                            tool_box["out"] = _execute_native_tool(
                                _n,
                                _a,
                                cwd,
                                profile,
                                cmd_timeout_sec=_t,
                                cancel_event=_c,
                                progress_callback=_http_lease_ok if progress_callback is not None else None,
                                lease_lost_event=_ll,
                                scratch_dir=scratch_dir,
                            )
                        except Exception as exc:
                            tool_box["out"] = json.dumps({"ok": False, "error": str(exc)})
                        finally:
                            tool_done.set()

                    t_tool = threading.Thread(target=_run_tool, daemon=True)
                    t_tool.start()
                    while not tool_done.is_set():
                        if not _http_lease_ok():
                            tool_cancel.set()
                            return ExecutionResult(
                                ok=False,
                                output=final_content,
                                usage_source=_http_usage_source(),
                                exit_code=125,
                                provider=profile.name,
                                model=profile.model,
                                input_tokens=total_in_tok,
                                output_tokens=total_out_tok,
                                cached_input_tokens=total_cached_in_tok,
                                actual_usd=_accrued_cost(),
                                known_usd=provable_floor_now,
                                error="progress_lease_lost",
                            )
                        rem_t_wait = deadline - time.monotonic()
                        if rem_t_wait <= 0:
                            break
                        tool_done.wait(
                            timeout=min(0.1, rem_t_wait) if progress_callback is not None else max(0.1, rem_t_wait)
                        )
                    if not tool_done.is_set():
                        tool_cancel.set()
                        return ExecutionResult(
                            ok=False,
                            output=final_content,
                            usage_source=_http_usage_source(),
                            exit_code=124,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error=f"dispatch timeout exceeded ({timeout_sec}s)",
                        )
                    tool_out = str(tool_box.get("out") or "")
                    if tool_lease_lost_ev.is_set():
                        return ExecutionResult(
                            ok=False,
                            output=final_content,
                            usage_source=_http_usage_source(),
                            exit_code=125,
                            provider=profile.name,
                            model=profile.model,
                            input_tokens=total_in_tok,
                            output_tokens=total_out_tok,
                            cached_input_tokens=total_cached_in_tok,
                            actual_usd=_accrued_cost(),
                            known_usd=provable_floor_now,
                            error="progress_lease_lost",
                        )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "content": tool_out,
                    }
                )
            continue

        plain_content_cands = [msg.get("content"), *msg_dups.get("content", [])]
        if (
            "content" not in msg
            or (_STRICT_HTTP_TOOL_SCHEMA.get() and "content" in msg_dups)
            or not all(type(v) is str and _is_valid_utf8_str(v) for v in plain_content_cands)
        ):
            return ExecutionResult(
                ok=False,
                output="",
                usage_source=_http_usage_source(),
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                known_usd=provable_floor_now,
                error="invalid_response_schema: missing message.content",
            )
        final_content = msg["content"].encode("utf-8", errors="replace").decode("utf-8")
        if time.monotonic() >= deadline:
            return ExecutionResult(
                ok=False,
                output=final_content,
                usage_source=_http_usage_source(),
                exit_code=124,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                known_usd=provable_floor_now,
                error=f"dispatch timeout exceeded ({timeout_sec}s)",
            )
        break
    else:
        known_cost = _known_cost()
        cost_final = _accrued_cost()
        provable_final = _opt_provable_floor()
        if (
            profile_is_paid(profile)
            and budget_cap >= 0
            and known_cost > budget_cap + 1e-9
        ):
            return ExecutionResult(
                ok=False,
                output=final_content,
                usage_source=_http_usage_source(),
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=max(known_cost, cost_final) if cost_final is not None else known_cost,
                known_usd=provable_final,
                error=f"tool loop budget cap exceeded ({known_cost:.6f} > {budget_cap:.6f} USD)",
            )
        return ExecutionResult(
            ok=False,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost_final,
            known_usd=provable_final,
            error="invalid_tool_call" if saw_null_tool_call else f"exceeded max_tool_turns={max_tool_turns}",
        )

    cost: float | None = _accrued_cost()
    known_cost = _known_cost()
    provable_floor = _opt_provable_floor()
    if (
        profile_is_paid(profile)
        and budget_cap >= 0
        and known_cost > budget_cap + 1e-9
    ):
        return ExecutionResult(
            ok=False,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=max(known_cost, cost) if cost is not None else known_cost,
            known_usd=provable_floor,
            error=f"tool loop budget cap reached ({known_cost:.6f} > {budget_cap:.6f} USD)",
        )

    if not enable_tools:
        return ExecutionResult(
            ok=True,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost,
            known_usd=cost if cost is not None else provable_floor,
            cached_input_tokens=total_cached_in_tok,
        )

    if not _http_lease_ok():
        return ExecutionResult(
            ok=False,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=125,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            cached_input_tokens=total_cached_in_tok,
            actual_usd=cost,
            known_usd=cost if cost is not None else provable_floor,
            error="progress_lease_lost",
        )

    try:
        apply_err = _apply_structured_edits_if_present(
            final_content,
            cwd,
            deadline=deadline,
            progress_callback=_http_lease_ok if progress_callback is not None else None,
        )
    except Exception as exc:
        apply_err = str(exc)
    if apply_err == "progress_lease_lost" or not _http_lease_ok():
        return ExecutionResult(
            ok=False,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=125,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            cached_input_tokens=total_cached_in_tok,
            actual_usd=cost,
            known_usd=cost if cost is not None else provable_floor,
            error="progress_lease_lost",
        )
    if apply_err is not None:
        return ExecutionResult(
            ok=False,
            output=final_content,
            usage_source=_http_usage_source(),
            exit_code=124 if "deadline exceeded" in str(apply_err) else 1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost,
            known_usd=cost if cost is not None else provable_floor,
            error=str(apply_err),
        )

    return ExecutionResult(
        ok=True,
        output=final_content,
        usage_source=_http_usage_source(),
        exit_code=0,
        provider=profile.name,
        model=profile.model,
        input_tokens=total_in_tok,
        output_tokens=total_out_tok,
        cached_input_tokens=total_cached_in_tok,
        actual_usd=cost,
        known_usd=cost if cost is not None else provable_floor,
    )
