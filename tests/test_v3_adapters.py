"""Kapi 3.2 worker protocol contracts. Injected transports are not a certification run."""

import io
import json
import subprocess
from dataclasses import replace

import pytest

from kapi.v3 import router


@pytest.mark.parametrize(
    ("rates", "tokens", "cached", "out", "expected"),
    [
        ((5, 1, 10), 10_000, 9_000, 1_000, 0.024),
        ((0, 1, 0), 1_000, 1_000, 0, 0.001),
    ],
)
def test_cached_http_billing(tmp_path, rates, tokens, cached, out, expected):
    p = replace(
        router.resolve_profile("deepseek"),
        api_key_env="",
        input_usd_per_1m=rates[0],
        cached_input_usd_per_1m=rates[1],
        output_usd_per_1m=rates[2],
    )
    usage = {
        "prompt_tokens": tokens,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens": out,
    }

    def opener(req, timeout):
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": "OK"}}], "usage": usage}
            ).encode()
        )

    result = router.dispatch_profile(
        p, prompt="check", cwd=tmp_path, http_opener=opener
    )
    assert result.ok and result.actual_usd == pytest.approx(expected)
    assert result.cached_input_tokens == cached
    assert (
        router.estimate_max_reservation_usd(
            p, max_input_tokens=tokens, max_output_tokens=out
        )
        >= expected
    )
    tiny = router.dispatch_profile(
        p,
        prompt="x" * 100,
        cwd=tmp_path,
        max_budget_usd=0.00001,
        http_opener=lambda *a, **kw: pytest.fail("unaffordable"),
    )
    assert not tiny.dispatched


def test_opencode_sends_pinned_model(tmp_path):
    profile = replace(router.resolve_profile("opencode"), model="openai/gpt-5")

    def runner(cmd, **kw):
        assert cmd[:2] == ["opencode", "run"]
        assert cmd[cmd.index("--model") + 1] == profile.model
        assert cmd.count("--model") == 1
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"type":"text","part":{"text":"done"}}', stderr=""
        )

    result = router.dispatch_profile(profile, prompt="go", cwd=tmp_path, runner=runner)
    assert result.ok


def test_gpt_http_dialect_tools_and_pure_text(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-placeholder")
    p = replace(
        router.resolve_profile("gpt"),
        model="gpt-5",
        input_usd_per_1m=1,
        output_usd_per_1m=2,
    )
    calls = []

    def request(req, timeout):
        data = json.loads(req.data)
        calls.append(data)
        assert (
            "temperature" not in data
            and "max_tokens" not in data
            and data["max_completion_tokens"] > 0
        )
        assert len(data["tools"]) == 5
        if len(calls) == 1:
            msg = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "a",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "score", "content": "31"}),
                        },
                    }
                ],
            }
        else:
            assert data["messages"][-1]["tool_call_id"] == "a"
            msg = {"role": "assistant", "content": "done"}
        return io.BytesIO(
            json.dumps(
                {
                    "model": "gpt-5-2026-01-01",
                    "choices": [{"message": msg}],
                    "usage": {"prompt_tokens": 130, "completion_tokens": 51},
                }
            ).encode()
        )

    result = router.dispatch_profile(p, prompt="go", cwd=tmp_path, http_opener=request)
    assert result.ok and result.actual_usd == pytest.approx(0.000464)
    assert (tmp_path / "score").read_text() == "31"
    text = replace(p, tool_mode="text")
    assert not router.check_profile_readiness(text)["ready"]
    assert router.check_profile_readiness(text, role="planner")["ready"]
    assert not router.dispatch_profile(
        text, prompt="go", cwd=tmp_path, http_opener=request
    ).dispatched
    assert not router.dispatch_profile(
        replace(p, base_url="https://example.com/responses"),
        prompt="go",
        cwd=tmp_path,
        http_opener=request,
    ).dispatched


@pytest.mark.parametrize(
    ("tool", "path", "reason"),
    [
        ("read_file", "../outside", "tool_scope_rejected"),
        ("write_file", ".git/hooks/example", "tool_scope_rejected"),
        ("new_tool", "unused", "unsupported_tool_call"),
    ],
)
def test_gpt_unknown_and_out_of_scope_rejected(tmp_path, tool, path, reason):
    p = replace(router.resolve_profile("deepseek"), api_key_env="")
    msg = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "a",
                "function": {
                    "name": tool,
                    "arguments": json.dumps(
                        {"path": path, "content": "should not happen"}
                    ),
                },
            }
        ],
    }
    result = router.dispatch_profile(
        p,
        prompt="go",
        cwd=tmp_path,
        http_opener=lambda *a, **kw: io.BytesIO(
            json.dumps({"choices": [{"message": msg}]}).encode()
        ),
    )
    assert not result.ok and result.error == reason and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("name", "expected", "transport"),
    [
        ("cc", "claude", "stdin"),
        ("codex", "codex", "stdin"),
        ("agy", "agy", "argv"),
        ("qoder", "qoder", "argv"),
        ("qwen-code", "qwen", "argv"),
        ("kimicode", "kimi", "argv"),
    ],
)
def test_cli_actual_argv_and_protocol(tmp_path, name, expected, transport):
    profile = router.resolve_profile(name)
    if name == "qoder":
        profile = replace(profile, vendor="alibaba", model="qwen3-coder-plus")

    def run(cmd, input, **kw):
        assert cmd[0] == expected and cmd[cmd.index("--model") + 1] == profile.model
        assert (
            (input == "go")
            if transport == "stdin"
            else (cmd[-1] == "go" and input is None)
        )
        assert kw["cwd"] == str(tmp_path)
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "type": "turn.completed" if name == "codex" else "result",
                    "result": "done",
                    "model": profile.model,
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                }
            ),
        )

    result = router.dispatch_profile(profile, prompt="go", cwd=tmp_path, runner=run)
    assert result.ok
    assert not router.dispatch_profile(
        profile, prompt="go", cwd=tmp_path, runner=run, enable_tools=False
    ).dispatched
    assert not router.profile_allowed_for_budget_policy(profile, "hard")
    if profile.reservation_usd:
        assert result.actual_usd is None


def test_codex_terminal_usage_dedup_identity_and_cost(tmp_path):
    p = router.resolve_profile("codex")
    done = {
        "type": "turn.completed",
        "usage": {"input_tokens": 1000, "output_tokens": 10},
    }
    logs = [{"type": "debug", "usage": {"input_tokens": 1_000_000}}, done, done]

    def runner(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 0, "\n".join(json.dumps(x) for x in logs)
        )

    result = router.dispatch_profile(p, prompt="go", cwd=tmp_path, runner=runner)
    assert result.ok and result.input_tokens == 1000 and result.output_tokens == 10
    logs.append({**done, "model": "other"})
    drift = router.dispatch_profile(p, prompt="go", cwd=tmp_path, runner=runner)
    assert (
        not drift.ok
        and drift.error == "model_identity_drift"
        and drift.actual_usd == result.actual_usd
    )


def test_real_cli_cancel_process_group(tmp_path, monkeypatch):
    local = tmp_path / "my-codex"
    local.write_text(
        "#!/bin/sh\ncase \"$*\" in *--help*) echo '--json --sandbox --model'; exit 0;; esac\nsleep 10\n"
    )
    local.chmod(0o700)
    profile = replace(
        router.resolve_profile("codex"), cli_bin=str(local), protocol="codex"
    )
    result = router.dispatch_profile(
        profile,
        prompt="go",
        cwd=tmp_path,
        timeout_sec=4,
        progress_callback=lambda: False,
    )
    assert (
        result.exit_code == 125
        and result.uncertain
        and result.error == "progress_lease_lost"
    )


def test_command_launcher_never_uses_unrestricted_shell(tmp_path, monkeypatch):
    from kapi.v3 import worker_commands

    monkeypatch.setattr(worker_commands.sys, "platform", "unsupported")
    with pytest.raises(ValueError, match="isolation unavailable"):
        worker_commands.commands("cat ../outside", tmp_path)
    assert worker_commands.commands("git add -- score", tmp_path)[0][-2:] == [
        "--",
        "score",
    ]
    with pytest.raises(ValueError):
        worker_commands.commands("git add -- ../outside", tmp_path)


def test_conflicting_cli_model_and_unproven_hard_limit_are_rejected(
    tmp_path, monkeypatch
):
    profile = replace(
        router.resolve_profile("opencode"),
        model="openai/gpt-5",
        cli_args=("run", "--model", "anthropic/claude-4"),
    )
    assert not router.dispatch_profile(
        profile, prompt="go", cwd=tmp_path, runner=lambda *a, **k: pytest.fail()
    ).dispatched
    monkeypatch.setattr(
        router, "_probe", lambda *a: "--max-budget-usd --model --print --output-format"
    )
    assert not router.profile_allowed_for_budget_policy(
        router.resolve_profile("claude"), "hard"
    )
