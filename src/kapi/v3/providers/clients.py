"""Seven first-class NativeWorker client adapters for Kapi v2.1.0 Meta-Harness.

1. AntigravityWorker (`agy`): --effort, --json-schema, stream-json, --resume, --settings, `agy acp`
2. CodexWorker (`codex`): --output-schema, exec resume/fork (always re-passing reasoning_effort!),
   --subagents/--no-subagents, `codex app-server`
3. ClaudeWorker (`claude`): stream-json --verbose, --json-schema, --effort, --resume, --fork-session,
   --forward-subagent-text, Kapi-signed --agents, --mcp-config
4. CursorWorker (`cursor-agent` / `agent`): --print, --output-format stream-json, --resume,
   --workspace, --sandbox enabled, --mode plan (read-only)
5. OrcaWorkerAdapter (`orca`): --effort, agent models/agent-context discovery, --retry-of vs
   --retry-request, --timeout-ms, remote --environment, worktree set --comment & reference add
6. T3WorkerAdapter (`t3`): --option reasoningEffort=..., thread send/configure, settle/unsettle
7. MiniMaxCodeWorker (`mcode`): mcode exec --output-format=stream-json --session --effort
   --permission --max-steps --timeout + `@minimax-ai/code-acp`
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    NativeRunHandle,
    NativeRunRequest,
    ProviderCapabilities,
    ProviderSnapshot,
)
from .patterns import classify_usage_limit, probe_cli_snapshot


def _normalize_effort(effort: str) -> str:
    e = (effort or "").strip().lower()
    mapping = {
        "low": "low",
        "med": "medium",
        "medium": "medium",
        "high": "high",
        "xhigh": "xhigh",
        "max": "xhigh",
    }
    return mapping.get(e, "")


def _parse_jsonl_session_fields(raw_output: str) -> dict[str, Any]:
    session_id = ""
    turn_id = ""
    output_chunks: list[str] = []
    errors: list[str] = []
    tool_events: list[dict[str, Any]] = []
    usage_limit = None

    for line in (raw_output or "").splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        for k in ("session_id", "sessionId", "thread_id", "threadId", "chat_id", "chatId"):
            if not session_id and isinstance(ev.get(k), str) and ev[k].strip():
                session_id = ev[k].strip()
        for k in ("turn_id", "turnId", "runId", "run_id", "message_id"):
            if isinstance(ev.get(k), str) and ev[k].strip():
                turn_id = ev[k].strip()
        ev_type = str(ev.get("type") or "").lower()
        if ev_type in ("tool_use", "tool_call", "command_execution"):
            tool_events.append(ev)
        if ev_type in ("error", "turn.failed") or ev.get("is_error") is True:
            err_msg = str(ev.get("message") or ev.get("error") or ev.get("result") or "")
            if err_msg:
                errors.append(err_msg)
            ul = classify_usage_limit(err_msg, ev)
            if ul.kind != "none":
                usage_limit = ul.to_dict()
        text = ev.get("result") or ev.get("text") or ev.get("content")
        if isinstance(text, str) and text.strip():
            output_chunks.append(text.strip())

    if usage_limit is None and raw_output:
        ul = classify_usage_limit(raw_output)
        if ul.kind != "none":
            usage_limit = ul.to_dict()

    return {
        "native_session_id": session_id,
        "native_turn_id": turn_id,
        "output": output_chunks[-1] if output_chunks else "",
        "errors": errors,
        "tool_events": tool_events,
        "usage_limit": usage_limit,
    }


def _interrupt_pid(handle: NativeRunHandle) -> dict[str, Any]:
    if not handle.pid:
        return {"ok": False, "reason": "no_active_pid", "provider": handle.provider}
    try:
        pgid = os.getpgid(handle.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(handle.pid, signal.SIGTERM)
        return {"ok": True, "signal": "SIGTERM", "pid": handle.pid, "provider": handle.provider}
    except ProcessLookupError:
        return {"ok": True, "already_exited": True, "pid": handle.pid, "provider": handle.provider}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "pid": handle.pid, "provider": handle.provider}


class _BaseCliNativeWorker:
    name: str = ""
    binary: str = ""
    capabilities: ProviderCapabilities = ProviderCapabilities()
    version_args: tuple[str, ...] = ("--version",)
    help_args: tuple[str, ...] = ("--help",)

    def probe(
        self,
        *,
        ttl_sec: float = 300.0,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> ProviderSnapshot:
        return probe_cli_snapshot(
            self.name,
            self.binary,
            self.capabilities,
            ttl_sec=ttl_sec,
            version_args=self.version_args,
            help_args=self.help_args,
            runner=runner,
        )

    def observe(self, raw_output: str) -> dict[str, Any]:
        return _parse_jsonl_session_fields(raw_output)

    def interrupt(self, handle: NativeRunHandle) -> dict[str, Any]:
        return _interrupt_pid(handle)

    def reconcile(self, handle: NativeRunHandle) -> dict[str, Any]:
        alive = False
        if handle.pid:
            try:
                os.kill(handle.pid, 0)
                alive = True
            except OSError:
                alive = False
        return {
            "provider": self.name,
            "native_session_id": handle.native_session_id,
            "alive": alive,
            "transport": handle.transport,
        }


class AntigravityWorker(_BaseCliNativeWorker):
    """First-class Antigravity (`agy`) adapter with stream-json, --effort, --json-schema, --resume, and ACP."""

    name = "antigravity"
    binary = "agy"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=True,
        effort_control=True,
        session_resume=True,
        session_fork=False,
        interruptible=True,
        acp_transport=True,
        subagent_control=True,
    )

    def _common_flags(self, req: NativeRunRequest) -> list[str]:
        cmd = [self.binary, "--mode", "auto", "--sandbox", "--output-format", "stream-json"]
        model_tier = ""
        if req.model:
            cmd += ["--model", req.model]
            m_low = req.model.strip().lower()
            for suffix in ("none", "low", "medium", "high", "xhigh", "max"):
                if m_low.endswith(f"-{suffix}"):
                    model_tier = suffix
                    break
        eff = _normalize_effort(req.effort)
        if eff and (not model_tier or eff == model_tier):
            cmd += ["--effort", eff]
        if req.json_schema is not None:
            cmd += ["--json-schema", json.dumps(req.json_schema, separators=(",", ":"))]
        elif req.schema_path is not None:
            cmd += ["--json-schema", req.schema_path.read_text(encoding="utf-8")]
        if req.settings_path is not None:
            cmd += ["--settings", str(req.settings_path)]
        return cmd

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        return [*self._common_flags(req), "--print", req.prompt]

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("antigravity resume requires session_id")
        return [*self._common_flags(req), "--resume", req.session_id, "--print", req.prompt]

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        # Antigravity CLI does not support session fork; fail closed to cold start or resume
        return self.build_start_argv(req)

    def acp_argv(self) -> list[str]:
        return [self.binary, "acp"]


class CodexWorker(_BaseCliNativeWorker):
    """First-class Codex CLI adapter.

    CRITICAL invariant (verified on codex 0.179.0): `codex exec resume` drops prior
    reasoning_effort unless explicitly re-passed via `-c model_reasoning_effort=...`.
    """

    name = "codex"
    binary = "codex"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=True,
        effort_control=True,
        session_resume=True,
        session_fork=True,
        interruptible=True,
        app_server_transport=True,
        subagent_control=True,
    )

    def _shared_flags(self, req: NativeRunRequest) -> list[str]:
        flags: list[str] = ["--json"]
        if req.model:
            flags += ["--model", req.model]
        eff = _normalize_effort(req.effort)
        if eff:
            # Always re-pass reasoning effort on both start AND resume/fork!
            flags += ["-c", f'model_reasoning_effort="{eff}"']
        if req.schema_path is not None:
            flags += ["--output-schema", str(req.schema_path)]
        return flags

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        extra: list[str] = ["--sandbox", "workspace-write"]
        if req.subagents is True:
            extra.append("--subagents")
        elif req.subagents is False:
            extra.append("--no-subagents")
        return [self.binary, "exec", *extra, *self._shared_flags(req), "-"]

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("codex resume requires session_id")
        # codex-cli 0.179+: --sandbox belongs on parent `codex exec` BEFORE `resume <sid>`
        return [self.binary, "exec", "--sandbox", "workspace-write", "resume", req.session_id, *self._shared_flags(req), "-"]

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("codex fork requires session_id")
        return [self.binary, "exec", "--sandbox", "workspace-write", "fork", req.session_id, *self._shared_flags(req), "-"]

    def app_server_argv(self) -> list[str]:
        return [self.binary, "app-server"]


class ClaudeWorker(_BaseCliNativeWorker):
    """First-class Claude Code CLI adapter with stream-json --verbose, --json-schema, --effort, resume/fork, --agents."""

    name = "claude"
    binary = "claude"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=True,
        effort_control=True,
        session_resume=True,
        session_fork=True,
        interruptible=True,
        subagent_control=True,
    )

    def _common_flags(self, req: NativeRunRequest) -> list[str]:
        cmd = [
            self.binary,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            req.permission_mode or "acceptEdits",
        ]
        if req.model:
            cmd += ["--model", req.model]
        eff = _normalize_effort(req.effort)
        if eff:
            # Claude Code accepts low|medium|high|max
            c_eff = "max" if eff == "xhigh" else eff
            cmd += ["--effort", c_eff]
        if req.json_schema is not None:
            cmd += ["--json-schema", json.dumps(req.json_schema, separators=(",", ":"))]
        elif req.schema_path is not None:
            cmd += ["--json-schema", req.schema_path.read_text(encoding="utf-8")]
        if req.subagents is True:
            cmd.append("--forward-subagent-text")
        if req.agents_config is not None:
            cmd += ["--agents", json.dumps(req.agents_config, separators=(",", ":"))]
        if req.mcp_config_path is not None:
            cmd += ["--mcp-config", str(req.mcp_config_path)]
        return cmd

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        return self._common_flags(req)

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("claude resume requires session_id")
        return [*self._common_flags(req), "--resume", req.session_id]

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("claude fork requires session_id")
        return [*self._common_flags(req), "--resume", req.session_id, "--fork-session"]


class OrcaWorkerAdapter(_BaseCliNativeWorker):
    """First-class Orca orchestration adapter exploiting --effort, agent models/context, retry flags, timeout, remote env."""

    name = "orca"
    binary = "orca"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=False,
        effort_control=True,
        session_resume=True,
        session_fork=False,
        interruptible=True,
        subagent_control=True,
        remote_environment=True,
    )

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        env_name = (req.environment or "local").strip() or "local"
        cmd = [
            self.binary,
            "orchestration",
            "worker-start",
            "--environment",
            env_name,
            "--worktree",
            f"path:{req.cwd}",
            "--full",
            "--json",
        ]
        if req.model:
            cmd += ["--model", req.model]
            eff = _normalize_effort(req.effort)
            if eff:
                cmd += ["--effort", eff]
        if req.timeout_sec > 0:
            cmd += ["--timeout-ms", str(int(req.timeout_sec * 1000))]
        if req.retry_of:
            cmd += ["--retry-of", req.retry_of]
        elif req.retry_request:
            cmd += ["--retry-request", req.retry_request]
        return cmd

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if req.session_id and not req.retry_of:
            req = NativeRunRequest(
                prompt=req.prompt,
                cwd=req.cwd,
                model=req.model,
                effort=req.effort,
                session_id=req.session_id,
                timeout_sec=req.timeout_sec,
                environment=req.environment,
                retry_of=req.session_id,
            )
        return self.build_start_argv(req)

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        return self.build_start_argv(req)

    def discover_models_argv(self, agent_id: str, *, environment: str = "local") -> list[str]:
        return [self.binary, "agent", "models", "--agent", agent_id, "--environment", environment, "--json"]

    def agent_context_argv(self, *, worktree_path: Path, environment: str = "local") -> list[str]:
        return [
            self.binary,
            "agent-context",
            "--environment",
            environment,
            "--worktree",
            f"path:{worktree_path}",
            "--json",
        ]

    def worktree_comment_argv(self, *, worktree_path: Path, comment: str, environment: str = "local") -> list[str]:
        return [
            self.binary,
            "worktree",
            "set",
            "--environment",
            environment,
            "--worktree",
            f"path:{worktree_path}",
            "--comment",
            comment,
            "--json",
        ]

    def reference_add_argv(self, *, worktree_path: Path, path_or_url: str, environment: str = "local") -> list[str]:
        return [
            self.binary,
            "reference",
            "add",
            "--environment",
            environment,
            "--worktree",
            f"path:{worktree_path}",
            path_or_url,
            "--json",
        ]


class T3WorkerAdapter(_BaseCliNativeWorker):
    """First-class T3 Code CLI adapter with --option reasoningEffort, thread configure/send, settle/unsettle."""

    name = "t3"
    binary = "t3"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=False,
        effort_control=True,
        session_resume=True,
        session_fork=False,
        interruptible=True,
    )

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        cmd = [self.binary, "thread", "start", "--json"]
        if req.model:
            cmd += ["--model", req.model]
        eff = _normalize_effort(req.effort)
        if eff:
            cmd += ["--option", f"reasoningEffort={eff}"]
        return cmd

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("t3 resume requires thread session_id")
        cmd = [self.binary, "thread", "send", "--thread", req.session_id, "--json"]
        eff = _normalize_effort(req.effort)
        if eff:
            cmd += ["--option", f"reasoningEffort={eff}"]
        return cmd

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        return self.build_start_argv(req)

    def build_configure_argv(self, *, thread_id: str, model: str = "", effort: str = "") -> list[str]:
        cmd = [self.binary, "thread", "configure", "--thread", thread_id, "--json"]
        if model:
            cmd += ["--model", model]
        eff = _normalize_effort(effort)
        if eff:
            cmd += ["--option", f"reasoningEffort={eff}"]
        return cmd

    def build_settle_argv(self, *, thread_id: str, settle: bool = True) -> list[str]:
        verb = "settle" if settle else "unsettle"
        return [self.binary, "thread", verb, "--thread", thread_id, "--json"]


class MiniMaxCodeWorker(_BaseCliNativeWorker):
    """First-class MiniMax Code (`mcode`) CLI + `@minimax-ai/code-acp` adapter."""

    name = "mcode"
    binary = "mcode"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=False,
        effort_control=True,
        session_resume=True,
        session_fork=False,
        interruptible=True,
        acp_transport=True,
        subagent_control=True,
    )

    def _base_exec(self, req: NativeRunRequest) -> list[str]:
        cmd = [self.binary, "exec", "--output-format=stream-json"]
        if req.model:
            cmd += ["--model", req.model]
        eff = _normalize_effort(req.effort)
        if eff:
            cmd += ["--effort", eff]
        if req.permission_mode:
            cmd += ["--permission", req.permission_mode]
        if req.max_steps is not None and req.max_steps > 0:
            cmd += ["--max-steps", str(int(req.max_steps))]
        if req.timeout_sec > 0:
            cmd += ["--timeout", str(int(req.timeout_sec))]
        return cmd

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        return [*self._base_exec(req), req.prompt]

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("mcode resume requires session_id")
        return [*self._base_exec(req), "--session", req.session_id, req.prompt]

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        return self.build_start_argv(req)

    def acp_argv(self) -> list[str]:
        return ["npx", "-y", "@minimax-ai/code-acp"]


def resolve_cursor_binary(which_fn: Callable[[str], str | None] = shutil.which) -> str:
    """Resolve installed Cursor CLI executable (`cursor-agent` preferred, falling back to `agent`)."""
    if which_fn("cursor-agent"):
        return "cursor-agent"
    if which_fn("agent"):
        return "agent"
    return "cursor-agent"


class CursorWorker(_BaseCliNativeWorker):
    """First-class Cursor Agent CLI adapter (`cursor-agent` / `agent`) with stream-json, --resume, --workspace, --sandbox, --mode plan."""

    name = "cursor"
    binary = "cursor-agent"
    capabilities = ProviderCapabilities(
        structured_stream=True,
        json_schema=False,
        effort_control=False,
        session_resume=True,
        session_fork=False,
        interruptible=True,
        subagent_control=False,
    )

    def probe(self, *, ttl_sec: float = 300.0, runner: Callable[..., Any] = subprocess.run) -> ProviderSnapshot:
        exe = resolve_cursor_binary()
        return probe_cli_snapshot(self.name, exe, self.capabilities, ttl_sec=ttl_sec, runner=runner)

    def _base_flags(self, req: NativeRunRequest, *, readonly: bool = False) -> list[str]:
        exe = resolve_cursor_binary()
        cmd = [exe, "--print", "--output-format", "stream-json", "--sandbox", "enabled", "--workspace", str(req.cwd)]
        if readonly:
            cmd += ["--mode", "plan"]
        else:
            cmd.append("--force")
        if req.model and req.model != "auto":
            cmd += ["--model", req.model]
        return cmd

    def build_start_argv(self, req: NativeRunRequest) -> list[str]:
        return [*self._base_flags(req, readonly=False), req.prompt]

    def build_resume_argv(self, req: NativeRunRequest) -> list[str]:
        if not req.session_id:
            raise ValueError("cursor resume requires session_id")
        return [*self._base_flags(req, readonly=False), "--resume", req.session_id, req.prompt]

    def build_fork_argv(self, req: NativeRunRequest) -> list[str]:
        return self.build_start_argv(req)

    def build_readonly_argv(self, req: NativeRunRequest) -> list[str]:
        """Read-only plan-mode review invocation (never passes --force or --approve-mcps)."""
        return [*self._base_flags(req, readonly=True), req.prompt]
