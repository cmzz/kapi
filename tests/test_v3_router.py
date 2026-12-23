"""Tests for Kapi 3.0 vendor-agnostic multi-engine & Chinese/OSS model router."""

from __future__ import annotations

from dataclasses import replace
import json
import subprocess
from pathlib import Path

import pytest

from kapi.v3.router import (
    BUILTIN_PROFILES,
    CrossVendorViolationError,
    assert_cross_vendor,
    dispatch_profile,
    estimate_cost_usd,
    load_profiles,
    resolve_profile,
)


def test_builtin_profiles_include_chinese_oss_and_cli_tools() -> None:
    for name in ("deepseek", "qwen", "mimo", "glm", "kimi", "minimax", "ollama", "claude", "codex", "opencode", "dsh"):
        assert name in BUILTIN_PROFILES


def test_cross_vendor_enforcement() -> None:
    # Same vendor must fail
    with pytest.raises(CrossVendorViolationError):
        assert_cross_vendor("deepseek", "deepseek-r1")
    with pytest.raises(CrossVendorViolationError):
        assert_cross_vendor("deepseek", "dsh")
    with pytest.raises(CrossVendorViolationError):
        assert_cross_vendor("claude", "claude")

    # Different vendors succeed
    gen, ver = assert_cross_vendor("deepseek", "codex")
    assert gen.vendor == "deepseek"
    assert ver.vendor == "openai"

    gen2, ver2 = assert_cross_vendor("qwen", "claude")
    assert gen2.vendor == "alibaba"
    assert ver2.vendor == "anthropic"


def test_custom_toml_profile_override(tmp_path: Path) -> None:
    cfg = tmp_path / "v3-router.toml"
    cfg.write_text(
        """
[profiles.my-local-vllm]
vendor = "local-vllm"
adapter = "openai_compat"
tier = "local"
model = "qwen3-coder-32b-awq"
base_url = "http://127.0.0.1:8000/v1"
input_usd_per_1m = 0.0
output_usd_per_1m = 0.0
""",
        encoding="utf-8",
    )
    profiles = load_profiles(cfg)
    p = resolve_profile("my-local-vllm", profiles)
    assert p.vendor == "local-vllm"
    assert estimate_cost_usd(p, 500_000, 100_000) == 0.0


def test_openai_compat_dispatch_missing_key_fails_fast(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    p = resolve_profile("deepseek")
    res = dispatch_profile(p, prompt="hello", cwd=tmp_path)
    assert res.ok is False
    assert res.exit_code == 4
    assert "DEEPSEEK_API_KEY" in res.error


def test_openai_compat_dispatch_parses_usage_and_cost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    p = resolve_profile("deepseek")

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {
                    "choices": [{"message": {"content": "patched successfully"}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                }
            ).encode("utf-8")

    res = dispatch_profile(p, prompt="fix bug", cwd=tmp_path, http_opener=lambda req, timeout: FakeResp())
    assert res.ok is True
    assert res.output == "patched successfully"
    assert res.input_tokens == 1000
    assert res.output_tokens == 500
    assert res.actual_usd == estimate_cost_usd(p, 1000, 500)


def test_cli_dispatch_with_fake_runner(tmp_path: Path) -> None:
    p = replace(resolve_profile("opencode"), model="openai/gpt-5")

    def fake_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"text","part":{"text":"done"}}', stderr="")

    res = dispatch_profile(p, prompt="implement feature", cwd=tmp_path, runner=fake_runner)
    assert res.ok is True
    assert res.output == "done"


def test_p1_cli_timeout_returns_unknown_cost_none(tmp_path: Path) -> None:
    p = replace(resolve_profile("opencode"), model="openai/gpt-5")

    def timeout_runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=1)

    res = dispatch_profile(p, prompt="slow", cwd=tmp_path, timeout_sec=1, runner=timeout_runner)
    assert res.ok is False
    assert res.exit_code == 124
    assert res.actual_usd is None


def test_p1_http_adapter_applies_structured_code_edits_and_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), "commit", "-m", "init"], check=True)
    head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    p = resolve_profile("deepseek")
    bundle = json.dumps({"edits": [{"path": "app.py", "content": "X = 2\n"}], "commit_message": "bump X"})

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {"choices": [{"message": {"content": bundle}}], "usage": {"prompt_tokens": 200, "completion_tokens": 50}}
            ).encode("utf-8")

    res = dispatch_profile(p, prompt="bump X", cwd=repo, http_opener=lambda req, timeout: FakeResp())
    assert res.ok is True
    head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert head_after != head_before
    assert (repo / "app.py").read_text(encoding="utf-8") == "X = 2\n"


def test_openai_compat_native_tool_calling_loop_and_sandbox(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from kapi.v3 import router as _router

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-tools")
    repo = tmp_path / "repo_tools"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), "commit", "-m", "init"], check=True)
    head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    p = resolve_profile("deepseek")

    # Sandbox path-escape check
    esc = _router._execute_native_tool("read_file", {"path": "../outside.txt"}, repo, p)
    assert "path escapes workspace" in esc
    esc_abs = _router._execute_native_tool("write_file", {"path": "/tmp/evil_kapi.txt", "content": "x"}, repo, p)
    assert "path escapes workspace" in esc_abs

    # Multi-turn tool_calls sequence: list_files -> read_file -> edit_file -> run_command(git commit) -> final text
    turns = iter(
        [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}},
                                {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "app.py"})}},
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "c3",
                                    "type": "function",
                                    "function": {
                                        "name": "edit_file",
                                        "arguments": json.dumps({"path": "app.py", "old_text": "X = 1", "new_text": "X = 42"}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 150, "completion_tokens": 30},
            },
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "c4",
                                    "type": "function",
                                    "function": {
                                        "name": "run_command",
                                        "arguments": json.dumps(
                                            {"command": "git add app.py && git -c commit.gpgsign=false commit -m 'set X=42'"}
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 180, "completion_tokens": 25},
            },
            {
                "choices": [{"message": {"role": "assistant", "content": "Updated app.py to X = 42 and committed."}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 15},
            },
        ]
    )

    seen_tools_flag: list[bool] = []

    class FakeResp:
        def __init__(self, body: dict) -> None:
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(self._body).encode("utf-8")

    def fake_opener(req, timeout):
        payload = json.loads(req.data.decode("utf-8"))
        seen_tools_flag.append("tools" in payload)
        return FakeResp(next(turns))

    p = resolve_profile("deepseek")
    res = dispatch_profile(p, prompt="Update X to 42", cwd=repo, http_opener=fake_opener)
    assert res.ok is True
    assert all(seen_tools_flag) and len(seen_tools_flag) == 4
    assert res.input_tokens == 630
    assert res.output_tokens == 90
    assert res.actual_usd and res.actual_usd > 0
    assert (repo / "app.py").read_text(encoding="utf-8") == "X = 42\n"
    head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert head_after != head_before

    # .git write protection
    git_blk = _router._execute_native_tool("write_file", {"path": ".git/hooks/pre-commit", "content": "evil"}, repo, p)
    assert "cannot modify .git metadata" in git_blk

    # enable_tools=False omits tools from payload (used by autonomous replanner)
    seen_no_tools: list[bool] = []

    def no_tools_opener(req, timeout):
        payload = json.loads(req.data.decode("utf-8"))
        seen_no_tools.append("tools" in payload)
        return FakeResp({"choices": [{"message": {"role": "assistant", "content": "{\"tasks\": []}"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    res_nt = dispatch_profile(p, prompt="plan", cwd=repo, enable_tools=False, http_opener=no_tools_opener)
    assert res_nt.ok is True
    assert seen_no_tools == [False]

    # Multi-turn hard budget cap prevents overspending reserved USD
    def expensive_opener(req, timeout):
        return FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100_000, "completion_tokens": 5_000},
            }
        )

    res_cap = dispatch_profile(p, prompt="loop", cwd=repo, max_budget_usd=0.04, http_opener=expensive_opener)
    assert res_cap.ok is False
    assert "stay within budget" in res_cap.error
    assert res_cap.actual_usd is not None and res_cap.actual_usd <= 0.04

    # Zero or tiny budget cap rejected BEFORE turn 0
    res_zero = dispatch_profile(p, prompt="loop", cwd=repo, max_budget_usd=0.0, http_opener=expensive_opener)
    assert res_zero.ok is False
    assert "budget cap reached" in res_zero.error

    # IncompleteRead and tool_calls=[None] are handled gracefully without crashing
    import http.client

    def incomplete_opener(req, timeout):
        raise http.client.IncompleteRead(b"partial")

    res_inc = dispatch_profile(p, prompt="hi", cwd=repo, http_opener=incomplete_opener)
    assert res_inc.ok is False
    assert "http dispatch failed" in res_inc.error

    null_tc_turns = iter(
        [
            {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [None]}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            {"choices": [{"message": {"role": "assistant", "content": "done"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        ]
    )
    res_null_tc = dispatch_profile(p, prompt="hi", cwd=repo, http_opener=lambda req, timeout: FakeResp(next(null_tc_turns)))
    assert res_null_tc.ok is True
    assert res_null_tc.output == "done"


def test_http_unclassified_extra_tokens_charged_at_higher_rate(tmp_path: Path, monkeypatch) -> None:
    """Unclassified extra tokens (total_tokens > prompt + completion) MUST enforce higher-rate budget immediately."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    p = resolve_profile("deepseek")

    class FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    body = {
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 70_000, "completion_tokens": 13_000, "total_tokens": 92_000},
    }
    res = dispatch_profile(
        p,
        prompt="hi",
        cwd=tmp_path,
        max_budget_usd=0.0392,
        http_opener=lambda req, timeout: FakeResp(body),
    )
    assert res.ok is False
    assert "budget cap exceeded" in res.error.lower()
    assert res.actual_usd is not None and res.actual_usd > 0.0430

    # Total-only usage (32k tokens = $0.0352 at max_rate) MUST block next turn in preflight
    calls = {"n": 0}
    turns = iter(
        [
            {
                "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]}}],
                "usage": {"total_tokens": 32_000},
            },
            {"choices": [{"message": {"role": "assistant", "content": "should not run"}}], "usage": {"total_tokens": 100}},
        ]
    )

    def _opener(req, timeout):
        calls["n"] += 1
        return FakeResp(next(turns))

    res_tot = dispatch_profile(p, prompt="hi", cwd=tmp_path, max_budget_usd=0.0392, http_opener=_opener)
    assert res_tot.ok is False
    assert calls["n"] == 1

    # HTTP 500 with usage JSON MUST preserve over-budget billing
    import io
    import urllib.error

    def _err_opener(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            hdrs={},
            fp=io.BytesIO(json.dumps({"error": "boom", "usage": {"total_tokens": 40_000}}).encode("utf-8")),
        )

    res_err = dispatch_profile(p, prompt="hi", cwd=tmp_path, max_budget_usd=0.0392, http_opener=_err_opener)
    assert res_err.ok is False
    assert res_err.actual_usd is not None and res_err.actual_usd >= 0.044 - 1e-9

    # Non-finite max_budget_usd fails closed (no dispatch) for both HTTP and CLI
    res_nan = dispatch_profile(p, prompt="hi", cwd=tmp_path, max_budget_usd=float("nan"), http_opener=_opener)
    assert res_nan.ok is False
    assert calls["n"] == 1
    p_claude = resolve_profile("claude")
    res_cli_nan = dispatch_profile(
        p_claude,
        prompt="hi",
        cwd=tmp_path,
        max_budget_usd=float("nan"),
        runner=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not invoke CLI")),
    )
    assert res_cli_nan.ok is False
    assert res_cli_nan.dispatched is False

    # Truncated HTTP 500 raising IncompleteRead MUST still parse complete usage in .partial
    import http.client

    class _PartialErr(urllib.error.HTTPError):
        def read(self, amt=None):
            raise http.client.IncompleteRead(
                json.dumps({"error": "partial", "usage": {"total_tokens": 40_000}}).encode("utf-8")
            )

    res_ir = dispatch_profile(
        p,
        prompt="hi",
        cwd=tmp_path,
        max_budget_usd=0.0392,
        http_opener=lambda req, timeout: (_ for _ in ()).throw(
            _PartialErr(req.full_url, 500, "Internal Server Error", hdrs={}, fp=None)
        ),
    )
    assert res_ir.ok is False
    assert res_ir.actual_usd is not None and res_ir.actual_usd >= 0.044 - 1e-9

    # Total-only 10k tokens on a 36KB prompt MUST NOT falsely trigger budget violation
    res_big_prompt = dispatch_profile(
        p,
        prompt="x" * 36_000,
        cwd=tmp_path,
        max_budget_usd=0.0392,
        http_opener=lambda req, timeout: FakeResp(
            {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"total_tokens": 10_000}}
        ),
    )
    assert res_big_prompt.ok is True

    # Truncated HTTP 200 chunked response raising IncompleteRead MUST still preserve known overrun billing
    class _Chunked200Resp:
        def __init__(self):
            self._n = 0

        def read1(self, amt=4096):
            self._n += 1
            if self._n == 1:
                return json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"total_tokens": 41_000}}
                ).encode("utf-8")
            raise http.client.IncompleteRead(b"")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    res_200_ir = dispatch_profile(
        p,
        prompt="hi",
        cwd=tmp_path,
        max_budget_usd=0.0392,
        http_opener=lambda req, timeout: _Chunked200Resp(),
    )
    assert res_200_ir.ok is False
    assert res_200_ir.actual_usd is not None and res_200_ir.actual_usd >= 0.045 - 1e-9

    # Zero-arg read() raising IncompleteRead with >64KB JSON usage MUST still preserve overrun billing
    class _ZeroArgIRResp:
        def read(self):
            payload = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": "a" * 66_000}}], "usage": {"total_tokens": 41_000}}
            ).encode("utf-8")
            raise http.client.IncompleteRead(payload)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    res_z_ir = dispatch_profile(
        p,
        prompt="hi",
        cwd=tmp_path,
        max_budget_usd=0.0392,
        http_opener=lambda req, timeout: _ZeroArgIRResp(),
    )
    assert res_z_ir.ok is False
    assert res_z_ir.actual_usd is not None and res_z_ir.actual_usd >= 0.045 - 1e-9


def test_kapi_31_cli_cached_billing_env_passthrough_and_tool_free_guard(tmp_path: Path, monkeypatch) -> None:
    """Codex JSONL cached_input_tokens applies cache discount, scrubbed env passes proxy/auth safely, and enable_tools=False prevents structured file edits."""
    import subprocess as _sp

    codex_p = resolve_profile("codex")
    assert "--json" in codex_p.cli_args

    # 1. Scrubbed worker env preserves OPENAI_API_KEY, CODEX_HOME, HTTPS_PROXY, while scrubbing KAPI_* & unrelated keys
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.setenv("CODEX_HOME", "/tmp/codex-home-test")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("MIMO_API_KEY", "unrelated-secret")
    monkeypatch.setenv("KAPI_ORACLE_OUT", "/tmp/secret-oracle-out")

    captured_envs: list[dict[str, str]] = []

    def _fake_runner_nocache(cmd, **kwargs):
        captured_envs.append(dict(kwargs.get("env") or {}))
        event = {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 24763,
                "cached_input_tokens": 0,
                "output_tokens": 122,
                "reasoning_output_tokens": 0,
            },
        }
        return _sp.CompletedProcess(cmd, 0, stdout=json.dumps(event) + "\n", stderr="")

    def _fake_runner_cached(cmd, **kwargs):
        event = {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 24763,
                "cached_input_tokens": 24448,
                "output_tokens": 122,
                "reasoning_output_tokens": 0,
            },
        }
        return _sp.CompletedProcess(cmd, 0, stdout=json.dumps(event) + "\n", stderr="")

    res_no_cache = dispatch_profile(codex_p, prompt="fix bug", cwd=tmp_path, runner=_fake_runner_nocache)
    res_cached = dispatch_profile(codex_p, prompt="fix bug", cwd=tmp_path, runner=_fake_runner_cached)

    assert res_no_cache.ok is True and res_cached.ok is True
    assert res_no_cache.cached_input_tokens == 0
    assert res_cached.cached_input_tokens == 24448
    assert res_no_cache.actual_usd is not None and res_cached.actual_usd is not None
    # Cached run must cost strictly less than uncached run!
    assert res_cached.actual_usd < res_no_cache.actual_usd * 0.4

    env_used = captured_envs[0]
    assert env_used["OPENAI_API_KEY"] == "sk-openai-test"
    assert env_used["CODEX_HOME"] == "/tmp/codex-home-test"
    assert env_used["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert "MIMO_API_KEY" not in env_used
    assert "KAPI_ORACLE_OUT" not in env_used

    # 2. enable_tools=False on openai_compat MUST NOT execute structured JSON file edits even if model emits them
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    ds_p = resolve_profile("deepseek")
    wt = tmp_path / "review_wt"
    wt.mkdir()

    class FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    sneaky_content = json.dumps(
        {"verdict": "approve", "edits": [{"path": "unexpected_edit.txt", "content": "should never be written"}]}
    )
    res_tf = dispatch_profile(
        ds_p,
        prompt="Review only",
        cwd=wt,
        enable_tools=False,
        max_budget_usd=0.5,
        http_opener=lambda req, timeout: FakeResp(
            {
                "choices": [{"message": {"role": "assistant", "content": sneaky_content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 60},
            }
        ),
    )
    assert res_tf.ok is True
    assert res_tf.cached_input_tokens == 60
    assert not (wt / "unexpected_edit.txt").exists()

    # 3. Paid non-JSON CLI retains reservation (actual_usd=None) instead of under-billing;
    # unpinned multi-provider aggregator CLI (opencode) requires explicit underlying vendor/model binding
    dsh_p = resolve_profile("dsh")
    res_non_json = dispatch_profile(
        dsh_p,
        prompt="fix tests",
        cwd=tmp_path,
        runner=lambda cmd, **kw: _sp.CompletedProcess(cmd, 0, stdout="done\n", stderr=""),
    )
    assert res_non_json.ok is True
    assert res_non_json.actual_usd is None

    with pytest.raises(CrossVendorViolationError, match="aggregator"):
        assert_cross_vendor("opencode", "qwen")

    cfg_oc = tmp_path / "oc-pinned.toml"
    cfg_oc.write_text(
        """
[profiles.oc_qwen]
vendor = "opencode"
adapter = "cli"
tier = "cheap"
model = "opencode-default"
cli_bin = "opencode"
cli_args = ["run", "--model", "alibaba/qwen3-coder-plus"]
input_usd_per_1m = 0.35
output_usd_per_1m = 1.40
""",
        encoding="utf-8",
    )
    profs = load_profiles(cfg_oc)
    with pytest.raises(CrossVendorViolationError):
        assert_cross_vendor("oc_qwen", "qwen", profiles=profs)
    g_oc, v_ds = assert_cross_vendor("oc_qwen", "deepseek", profiles=profs)
    assert g_oc.name == "oc_qwen" and v_ds.name == "deepseek"

    # 4. Custom aggregator alias with arbitrary custom vendor label is detected by cli_bin basename,
    # large verbose stdout on non-JSON CLI does NOT fabricate overspend, and cached_input_usd_per_1m > 0 counts as paid.
    from kapi.v3.router import estimate_max_reservation_usd, is_aggregator_profile, profile_is_paid

    cfg_alias = tmp_path / "oc-alias.toml"
    cfg_alias.write_text(
        """
[profiles.oc_custom_unpinned]
vendor = "my_custom_gateway"
adapter = "cli"
tier = "cheap"
model = "router-auto"
cli_bin = "/usr/local/bin/opencode"
cli_args = ["run"]
input_usd_per_1m = 0.0
output_usd_per_1m = 0.0
cached_input_usd_per_1m = 0.50

[profiles.oc_custom_qwen]
vendor = "my_custom_gateway"
adapter = "cli"
tier = "cheap"
model = "router-auto"
cli_bin = "/usr/local/bin/opencode"
cli_args = ["run", "--model=alibaba/qwen3-coder-plus"]
input_usd_per_1m = 0.35
output_usd_per_1m = 1.40
""",
        encoding="utf-8",
    )
    alias_profs = load_profiles(cfg_alias)
    assert is_aggregator_profile(alias_profs["oc_custom_unpinned"]) is True
    assert profile_is_paid(alias_profs["oc_custom_unpinned"]) is True
    assert estimate_max_reservation_usd(alias_profs["oc_custom_unpinned"]) > 0.0
    with pytest.raises(CrossVendorViolationError, match="aggregator"):
        assert_cross_vendor("oc_custom_unpinned", "deepseek", profiles=alias_profs)
    with pytest.raises(CrossVendorViolationError):
        assert_cross_vendor("oc_custom_qwen", "qwen", profiles=alias_profs)

    res_verbose = dispatch_profile(
        dsh_p,
        prompt="fix tests",
        cwd=tmp_path,
        max_budget_usd=0.05,
        runner=lambda cmd, **kw: _sp.CompletedProcess(cmd, 0, stdout="X" * 200_000, stderr=""),
    )
    assert res_verbose.ok is True
    assert res_verbose.actual_usd is None
    assert "budget_exceeded" not in res_verbose.error


@pytest.mark.parametrize("diagnostic", ["permission denied", "authentication required", "quota", "model not found"])
@pytest.mark.parametrize("status", [0, 1])
def test_identity_drift_is_not_masked_by_cli_diagnostics(tmp_path, diagnostic, status):
    profile = resolve_profile("codex")
    def runner(cmd, **kwargs):
        event = {"type": "turn.completed", "model": "other", "usage": {"input_tokens": 500, "output_tokens": 10}}
        return subprocess.CompletedProcess(cmd, status, json.dumps(event), diagnostic)
    result = dispatch_profile(profile, prompt="go", cwd=tmp_path, runner=runner)
    assert not result.ok and result.identity_drift and result.error == "model_identity_drift"
    assert result.input_tokens == 500 and result.output_tokens == 10
    if status == 0:
        assert result.actual_usd == estimate_cost_usd(profile, 500, 10)
    else:
        assert result.actual_usd is None


@pytest.mark.parametrize("timed_out", [False, True])
def test_identity_drift_preserves_cli_overrun_even_on_timeout(tmp_path, timed_out):
    profile = resolve_profile("codex")
    def runner(cmd, **kwargs):
        event = {"type": "turn.completed", "model": "other", "usage": {"input_tokens": 50000, "output_tokens": 10}}
        if timed_out:
            raise subprocess.TimeoutExpired(cmd, 1, output=json.dumps(event))
        return subprocess.CompletedProcess(cmd, 0, json.dumps(event), "permission")
    result = dispatch_profile(profile, prompt="go", cwd=tmp_path, runner=runner, max_budget_usd=0.01)
    assert not result.ok and result.identity_drift and result.error == "model_identity_drift"
    assert result.actual_usd == estimate_cost_usd(profile, 50000, 10)
    assert result.uncertain == timed_out


def test_http_drift_precedes_schema_failure_without_losing_cost(tmp_path):
    from io import BytesIO
    profile = replace(resolve_profile("deepseek"), api_key_env="")
    def request(req, timeout):
        return BytesIO(json.dumps({"model": "other", "usage": {"prompt_tokens": 500, "completion_tokens": 10}}).encode())
    result = dispatch_profile(profile, prompt="go", cwd=tmp_path, http_opener=request)
    assert not result.ok and result.identity_drift and result.error == "model_identity_drift"
    assert result.actual_usd == estimate_cost_usd(profile, 500, 10)


def test_router_and_daemon_quarantine_real_commit_if_model_drift_coincides_with_permission_warning(tmp_path):
    from kapi.v3 import daemon
    from kapi.v3.store import KapiStore
    from test_v3_daemon_and_cli import _git, _init_git_repo

    repo = _init_git_repo(tmp_path)
    head = _git(repo, "rev-parse", "main")
    control = KapiStore(tmp_path / "kapi.db")
    goal = control.create_goal(title="Identity", objective="improve score", repo_root=repo,
                               oracle_cmd="python3 oracle.py", generator_profile="codex",
                               verifier_profile="deepseek", budget_policy="soft")
    gid = goal["goal_id"]
    control.add_task(gid, subject="score", description="write a candidate")
    candidates = []

    def transport(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        (cwd / "score.txt").write_text("100\n")
        _git(cwd, "add", "score.txt")
        _git(cwd, "commit", "-m", "wrong model")
        candidates.append(_git(cwd, "rev-parse", "HEAD"))
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "type": "turn.completed", "model": "other", "usage": {"input_tokens": 500, "output_tokens": 10},
        }), "permission denied while checking optional resource")

    def worker(profile, *, prompt, cwd, max_budget_usd, **kw):
        return dispatch_profile(profile, prompt=prompt, cwd=cwd, runner=transport, max_budget_usd=max_budget_usd)

    tick = daemon.run_tick(control, gid, worktree_base=tmp_path / "work", dispatch_fn=worker,
                           oracle_fn=lambda *a, **k: pytest.fail("identity drift reached verification"))
    assert tick["action"] == "worker_failed" and tick["error"] == "model_identity_drift"
    assert len(candidates) == 1 and candidates[0] != head
    assert _git(repo, "rev-parse", goal["goal_branch"]) == head
    assert not control.list_checkpoints(gid)
    budget = control.get_budget_snapshot(gid)
    assert budget.total_reserved_usd == 0
    assert budget.total_committed_usd == estimate_cost_usd(resolve_profile("codex"), 500, 10)


@pytest.mark.parametrize("kind",["result","error","turn.failed"])
def test_error_event_still_binds_reported_model(tmp_path,kind):
    def transport(cmd,**kwargs):
        return subprocess.CompletedProcess(cmd,1,json.dumps({
            "type":kind,"is_error":True,"model":"other",
            "modelUsage":{"other":{"inputTokens":500}},
        }),"permission denied")
    result=dispatch_profile(resolve_profile("claude"),prompt="go",cwd=tmp_path,runner=transport,max_budget_usd=0.5)
    assert not result.ok and result.identity_drift and result.error=="model_identity_drift"
