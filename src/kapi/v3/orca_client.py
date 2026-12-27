"""Versioned Orca CLI JSON transport client for Kapi v3.

Enforces Orca CLI v1.4+ empirical contracts:
- Resolves CLI binary via ``ORCA_CLI_COMMAND`` / ``ORCA_DEV_REPO_ROOT`` / platform rules.
- Always pins ``--environment local`` (local-only in Phase 1-2; no implicit remote ``--on``).
- Uses ``--spec-file`` and ``--body-file`` temp files (no shell quoting or heredocs).
- Uses ``--worktree path:<kapi_wt>`` without creation-only flags (existing worktrees
  never rerun setup; ``--display-name`` belongs on ``task-create``).
- Passes ``--full --json`` on ``worker-start`` so unobserved turns never silently succeed.
- Never maps ``orca`` as a vendor identity; maps only Kapi profile names to Orca agent IDs.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class OrcaError(Exception):
    """Structured error raised on Orca CLI invocation or response contract failure."""

    def __init__(self, message: str, *, code: str = "orca_error", returncode: int = 1, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.returncode = returncode
        self.payload = payload or {}


class CoordinatorDisconnectedError(OrcaError):
    """Raised when the caller's Orca coordinator terminal handle is absent or dead."""


# Mapping from Kapi profile names / protocols to Orca `--agent` IDs.
# Transport mapping ONLY: underlying vendor identity ALWAYS stays on the Kapi ModelProfile.
PROFILE_TO_ORCA_AGENT: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "cc": "claude",
    "codex": "codex",
    "mimo": "mimo-code",
    "mimo-code": "mimo-code",
    "mcode": "mcode",
    "minimax-code": "mcode",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "opencode": "opencode",
    "cursor": "cursor",
    "dsh": "dsh",
    "zcode": "zcode",
    "openclaw": "openclaw",
    "omp": "omp",
}

# Agents that accept `--model` (and `--effort` with `--model`) in Orca `worker-start`.
AGENTS_SUPPORTING_MODEL = frozenset({"claude", "codex", "copilot", "cursor", "antigravity", "opencode", "dsh", "omp", "mcode"})

COORDINATOR_DISCONNECT_CODES = frozenset({"no_active_sender_terminal", "sender_terminal_not_found", "coordinator_not_bound", "invalid_sender_terminal", "terminal_not_found"})


def resolve_orca_executable(override: str | None = None) -> str:
    """Resolve the Orca CLI executable per the version-matched orca-cli contract."""
    if override and override.strip():
        return override.strip()
    env_cmd = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if env_cmd:
        return env_cmd
    if os.environ.get("ORCA_DEV_REPO_ROOT", "").strip():
        return "orca-dev"
    if platform.system().lower() == "linux" and not os.environ.get("ORCA_TERMINAL_HANDLE", "").strip():
        return "orca-ide"
    return "orca"


def resolve_orca_agent_id(profile_name: str, *, cli_bin: str = "") -> str:
    """Resolve a Kapi profile name/binary to an Orca ``--agent`` identifier."""
    key = (profile_name or "").strip().lower()
    if key in PROFILE_TO_ORCA_AGENT:
        return PROFILE_TO_ORCA_AGENT[key]
    bin_key = Path(cli_bin).name.strip().lower() if cli_bin else ""
    if bin_key in PROFILE_TO_ORCA_AGENT:
        return PROFILE_TO_ORCA_AGENT[bin_key]
    raise OrcaError(f"profile {profile_name!r} has no supported Orca agent mapping", code="unsupported_orca_agent")


def format_worker_display_name(task_label: str, subject: str, agent_id: str) -> str:
    """Format a restrained, high-signal display label for Orca UI rows."""
    clean_subj = " ".join((subject or "").split()).strip()
    if len(clean_subj) > 42:
        clean_subj = clean_subj[:39].rstrip() + "..."
    return f"[Kapi] {task_label} · {clean_subj} ({agent_id})"


@dataclass(frozen=True)
class OrcaCallResult:
    ok: bool
    returncode: int
    data: dict[str, Any]
    error_code: str = ""
    error_message: str = ""
    raw_stdout: str = ""
    raw_stderr: str = ""


class OrcaClient:
    """Strict, local-pinned JSON client for the ``orca`` CLI."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        coordinator_handle: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout_sec: float = 30.0,
    ) -> None:
        self.executable = resolve_orca_executable(executable)
        self.coordinator_handle = (
            coordinator_handle.strip()
            if isinstance(coordinator_handle, str) and coordinator_handle.strip()
            else os.environ.get("ORCA_TERMINAL_HANDLE", "").strip()
        )
        self.runner = runner
        self.timeout_sec = float(timeout_sec)

    def with_handle(self, handle: str) -> OrcaClient:
        return OrcaClient(executable=self.executable, coordinator_handle=handle, runner=self.runner, timeout_sec=self.timeout_sec)

    def is_available(self) -> bool:
        if self.runner is not subprocess.run:
            return True
        return shutil.which(self.executable) is not None

    def _from_args(self, handle: str | None = None) -> list[str]:
        effective = (handle or self.coordinator_handle or "").strip()
        return ["--from", effective] if effective else []

    def _invoke(self, args: list[str], *, timeout_sec: float | None = None, allow_nonzero: bool = False, env_extra: dict[str, str] | None = None) -> OrcaCallResult:
        cmd = [self.executable, *args]
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        try:
            proc = self.runner(cmd, capture_output=True, text=True, errors="replace", timeout=timeout_sec or self.timeout_sec, check=False, env=env)
        except FileNotFoundError as exc:
            raise OrcaError(f"Orca executable not found: {self.executable}", code="orca_not_installed", returncode=127) from exc
        except subprocess.TimeoutExpired as exc:
            raise OrcaError(f"Orca command timed out: {' '.join(args[:3])}", code="orca_timeout", returncode=124) from exc
        except OSError as exc:
            raise OrcaError(f"Orca invocation failed: {exc}", code="orca_os_error", returncode=1) from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parsed = self._parse_json_output(stdout)
        expects_json = "--json" in args
        has_payload_error, err_code, err_msg = self._extract_payload_error(parsed, stderr=stderr, stdout=stdout)
        if not has_payload_error and proc.returncode == 0 and expects_json and not parsed:
            has_payload_error = True
            err_code = "invalid_json_response"
            err_msg = "Orca CLI returned empty or unparseable JSON output"

        ok = (proc.returncode == 0 and (bool(parsed) if expects_json else True) and not has_payload_error)
        if not ok and err_code in COORDINATOR_DISCONNECT_CODES:
            raise CoordinatorDisconnectedError(err_msg or f"Orca coordinator disconnected ({err_code})", code=err_code, returncode=proc.returncode, payload=parsed)
        if not ok and not allow_nonzero:
            raise OrcaError(
                err_msg or stderr or stdout or f"orca exited with {proc.returncode}",
                code=err_code or "orca_command_failed",
                returncode=proc.returncode,
                payload=parsed,
            )
        return OrcaCallResult(ok=ok, returncode=proc.returncode, data=parsed, error_code=err_code, error_message=err_msg, raw_stdout=stdout, raw_stderr=stderr)

    @staticmethod
    def _extract_payload_error(parsed: dict[str, Any], *, stderr: str, stdout: str) -> tuple[bool, str, str]:
        if not isinstance(parsed, dict) or not parsed:
            return False, "", ""

        def _clean(val: Any) -> str:
            return val.strip() if isinstance(val, str) else ""

        def _find_disconnect(obj: dict[str, Any]) -> tuple[str, str]:
            candidates: list[tuple[str, str]] = []
            raw_err = obj.get("error")
            if isinstance(raw_err, dict):
                candidates.append((_clean(raw_err.get("code")), _clean(raw_err.get("message"))))
            candidates.append((_clean(obj.get("code")), _clean(obj.get("message"))))
            for code, msg in candidates:
                if code in COORDINATOR_DISCONNECT_CODES:
                    err_str = _clean(raw_err) if isinstance(raw_err, str) else ""
                    return code, msg or err_str or stderr or stdout or code
            return "", ""

        # Coordinator disconnect codes always take highest precedence across envelope & nested result.
        nested = parsed.get("result")
        for scope in (parsed, nested) if isinstance(nested, dict) else (parsed,):
            d_code, d_msg = _find_disconnect(scope)
            if d_code:
                return True, d_code, d_msg

        def _inspect(obj: dict[str, Any]) -> tuple[bool, str, str]:
            raw_code = _clean(obj.get("code"))
            raw_msg = _clean(obj.get("message"))
            if "error" in obj:
                err_obj = obj.get("error")
                is_no_error = err_obj is None or err_obj is False or (isinstance(err_obj, str) and not err_obj.strip())
                if not is_no_error:
                    if isinstance(err_obj, dict):
                        ec = _clean(err_obj.get("code")) or raw_code or "orca_error"
                        em = _clean(err_obj.get("message")) or raw_msg or stderr or stdout or ec
                    elif isinstance(err_obj, str):
                        ec = raw_code or "orca_error"
                        em = err_obj.strip()
                    else:
                        ec = raw_code or "orca_error"
                        em = raw_msg or str(err_obj) or stderr or stdout or ec
                    return True, ec, em
            if "ok" in obj and obj.get("ok") is not True:
                ec = raw_code or "orca_error"
                em = raw_msg or stderr or stdout or f"orca_ok_{obj.get('ok')!r}"
                return True, ec, em
            return False, "", ""

        has_err, ec, em = _inspect(parsed)
        if has_err:
            return True, ec, em
        if isinstance(nested, dict):
            return _inspect(nested)
        return False, "", ""

    @staticmethod
    def _parse_json_output(stdout: str) -> dict[str, Any]:
        if not stdout:
            return {}
        try:
            obj = json.loads(stdout)
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            # Decode complete top-level JSON objects starting only at line boundaries.
            # Fail closed immediately on truncated `{...}`, top-level `[...]`/literals,
            # trailing junk on the same line, or multiple top-level JSON documents.
            decoder = json.JSONDecoder()
            docs: list[dict[str, Any]] = []
            pos = 0
            length = len(stdout)
            while pos < length:
                nl = stdout.find("\n", pos)
                line_end = length if nl < 0 else nl
                stripped = stdout[pos:line_end].lstrip()
                if not stripped:
                    pos = line_end + 1
                    continue
                if stripped.startswith("["):
                    return {}
                if stripped.startswith("{"):
                    json_start = line_end - len(stripped)
                    try:
                        obj, end = decoder.raw_decode(stdout, json_start)
                    except json.JSONDecodeError:
                        return {}
                    if not isinstance(obj, dict):
                        return {}
                    rest_nl = stdout.find("\n", end)
                    rest_end = length if rest_nl < 0 else rest_nl
                    if stdout[end:rest_end].strip():
                        return {}
                    docs.append(obj)
                    pos = rest_end + 1
                    continue
                try:
                    json.loads(stripped)
                except json.JSONDecodeError:
                    pos = line_end + 1
                    continue
                return {}
            return docs[0] if len(docs) == 1 else {}

    @staticmethod
    def _result_dict(payload: dict[str, Any]) -> dict[str, Any]:
        res = payload.get("result")
        return res if isinstance(res, dict) else payload

    # ── Status & Workspace Registration ──────────────────────────────────

    def status(self) -> dict[str, Any]:
        res = self._invoke(["status", "--json"])
        return self._result_dict(res.data)

    def installed_agents(self) -> list[dict[str, Any]]:
        res = self._invoke(["agent", "installed", "--json"])
        inner = self._result_dict(res.data)
        agents = inner.get("agents")
        return agents if isinstance(agents, list) else []

    def agent_models(self, agent_id: str, *, environment: str = "local") -> list[dict[str, Any]]:
        res = self._invoke(["agent", "models", "--agent", agent_id, "--environment", environment, "--json"], allow_nonzero=True)
        if not res.ok:
            return []
        inner = self._result_dict(res.data)
        models = inner.get("models")
        return models if isinstance(models, list) else []

    def agent_context(self, worktree_path: Path, *, environment: str = "local") -> dict[str, Any]:
        resolved = str(Path(worktree_path).resolve())
        res = self._invoke(["agent-context", "--environment", environment, "--worktree", f"path:{resolved}", "--json"], allow_nonzero=True)
        return self._result_dict(res.data) if res.ok else {}

    def worktree_set_comment(self, worktree_path: Path, comment: str, *, environment: str = "local") -> dict[str, Any]:
        resolved = str(Path(worktree_path).resolve())
        res = self._invoke(["worktree", "set", "--environment", environment, "--worktree", f"path:{resolved}", "--comment", comment, "--json"], allow_nonzero=True)
        return self._result_dict(res.data) if res.ok else {"ok": False, "error": res.error_message}

    def reference_add(self, worktree_path: Path, path_or_url: str, *, environment: str = "local") -> dict[str, Any]:
        resolved = str(Path(worktree_path).resolve())
        res = self._invoke(["reference", "add", "--environment", environment, "--worktree", f"path:{resolved}", path_or_url, "--json"], allow_nonzero=True)
        return self._result_dict(res.data) if res.ok else {"ok": False, "error": res.error_message}

    def worktree_show(self, worktree_path: Path) -> dict[str, Any] | None:
        resolved = str(Path(worktree_path).resolve())
        res = self._invoke(["worktree", "show", "--environment", "local", "--worktree", f"path:{resolved}", "--json"], allow_nonzero=True)
        if res.ok:
            return self._result_dict(res.data)
        if res.error_code == "selector_not_found":
            return None
        raise OrcaError(res.error_message or f"worktree show failed for {resolved}", code=res.error_code or "worktree_show_failed", returncode=res.returncode, payload=res.data)

    def ensure_workspace(self, repo_root: Path, worktree_path: Path) -> dict[str, Any]:
        """Ensure Orca recognizes a Kapi-created Git worktree before launching a worker.

        Kapi owns creation, gitdir integrity, and cleanup of the worktree. If Orca
        has not yet registered ``repo_root`` or hides external worktrees, register
        the repo and enable ``--external-worktree-visibility show``, then re-verify.
        """
        wt = Path(worktree_path).resolve()
        repo = Path(repo_root).resolve()
        existing = self.worktree_show(wt)
        if existing is not None:
            return existing

        # Register repo if absent (idempotent) and make external worktrees visible.
        add_res = self._invoke(["repo", "add", "--environment", "local", "--path", str(repo), "--kind", "git", "--json"], allow_nonzero=True)
        if not add_res.ok and add_res.error_code not in ("already_exists", "repo_already_added"):
            # Even if repo already exists under a different error code, try repo set + re-check.
            pass
        self._invoke(["repo", "set", "--environment", "local", "--repo", f"path:{repo}", "--external-worktree-visibility", "show", "--json"], allow_nonzero=True)
        verified = self.worktree_show(wt)
        if verified is None:
            raise OrcaError(f"Orca could not resolve Kapi worktree at path:{wt}; ensure {repo} is registered with external worktrees visible", code="worktree_not_visible_in_orca")
        return verified

    # ── Orchestration Run / Task / Worker Lifecycle ──────────────────────

    def run_create(self, objective: str, *, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "run-create", "--environment", "local", "--objective", objective, *self._from_args(handle)]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def run_use(self, run_id: str, *, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "run-use", "--environment", "local", "--id", run_id, *self._from_args(handle)]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def run_current(self, *, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "run-current", "--environment", "local", *self._from_args(handle), "--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def run_show(self, run_id: str) -> dict[str, Any]:
        args = ["orchestration", "run-show", "--environment", "local", "--id", run_id, "--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def task_create(
        self,
        *,
        run_id: str,
        spec_text: str,
        task_title: str,
        display_name: str,
        deps: list[str] | None = None,
        retry_request: str | None = None,
        handle: str | None = None,
    ) -> dict[str, Any]:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".md", prefix="kapi-orca-spec-", delete=False) as tf:
            tf.write(spec_text)
            spec_file = Path(tf.name)
        try:
            args = [
                "orchestration",
                "task-create",
                "--environment",
                "local",
                "--run",
                run_id,
                "--spec-file",
                str(spec_file),
                "--task-title",
                task_title,
                "--display-name",
                display_name,
                *self._from_args(handle),
            ]
            if deps:
                args += ["--deps", json.dumps(list(deps), ensure_ascii=True)]
            if retry_request:
                args += ["--retry-request", retry_request]
            args += ["--json", "--full"]
            return self._result_dict(self._invoke(args).data)
        finally:
            spec_file.unlink(missing_ok=True)

    def task_update(self, *, task_id: str, run_id: str, status: str, result: str | None = None, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "task-update", "--environment", "local", "--id", task_id, "--run", run_id, "--status", status, *self._from_args(handle)]
        if result is not None:
            args += ["--result", result]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def worker_start(
        self,
        *,
        run_id: str,
        orca_task_id: str,
        worktree_path: Path,
        agent_id: str,
        model: str | None = None,
        effort: str | None = None,
        keep_open: bool = False,
        retry_request: str | None = None,
        retry_of: str | None = None,
        timeout_ms: int | None = None,
        environment: str = "local",
        handle: str | None = None,
    ) -> dict[str, Any]:
        """Start one supervised Orca worker inside an existing Kapi-owned worktree.

        Per Orca v1.4.320+ CLI contract: creation flags (--setup, --name, --repo,
        --base-branch, --display-name, --comment) are rejected for existing worktrees
        and existing worktrees never rerun setup. ``--full --json`` ensures starts
        whose turn was not observed exit non-zero instead of silently returning 0.
        """
        resolved_wt = str(Path(worktree_path).resolve())
        env_name = (environment or "local").strip() or "local"
        args = [
            "orchestration",
            "worker-start",
            "--environment",
            env_name,
            "--run",
            run_id,
            "--task",
            orca_task_id,
            "--worktree",
            f"path:{resolved_wt}",
            "--agent",
            agent_id,
            *self._from_args(handle),
        ]
        if model and agent_id in AGENTS_SUPPORTING_MODEL:
            args += ["--model", model]
            if effort:
                args += ["--effort", effort]
        if timeout_ms is not None and timeout_ms > 0:
            args += ["--timeout-ms", str(int(timeout_ms))]
        if keep_open:
            args.append("--keep-open")
        if retry_of:
            args += ["--retry-of", retry_of]
        elif retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args, timeout_sec=max(60.0, self.timeout_sec)).data)

    def worker_show(self, dispatch_id: str) -> dict[str, Any]:
        args = ["orchestration", "worker-show", "--environment", "local", "--dispatch", dispatch_id, "--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def worker_read(self, dispatch_id: str, *, source: str = "auto", cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        args = ["orchestration", "worker-read", "--environment", "local", "--dispatch", dispatch_id, "--source", source, "--limit", str(int(limit))]
        if cursor:
            args += ["--cursor", cursor]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def worker_list(self, *, run_id: str, limit: int = 100) -> dict[str, Any]:
        args = ["orchestration", "worker-list", "--environment", "local", "--run", run_id, "--limit", str(int(limit)), "--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def worker_stop(self, dispatch_id: str, *, retry_request: str | None = None) -> OrcaCallResult:
        """Stop and fence a supervised worker; returns raw OrcaCallResult to inspect ``stop_unknown``."""
        args = ["orchestration", "worker-stop", "--environment", "local", "--dispatch", dispatch_id]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._invoke(args, allow_nonzero=True)

    def worker_abandon(self, dispatch_id: str, *, retry_request: str | None = None) -> OrcaCallResult:
        """Fence a worker without claiming its process stopped."""
        args = ["orchestration", "worker-abandon", "--environment", "local", "--dispatch", dispatch_id]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._invoke(args, allow_nonzero=True)

    def worker_release(self, dispatch_id: str, *, retry_request: str | None = None) -> OrcaCallResult:
        args = ["orchestration", "worker-release", "--environment", "local", "--dispatch", dispatch_id]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._invoke(args, allow_nonzero=True)

    def worker_keep_open(self, dispatch_id: str) -> OrcaCallResult:
        args = ["orchestration", "worker-keep-open", "--environment", "local", "--dispatch", dispatch_id, "--json", "--full"]
        return self._invoke(args, allow_nonzero=True)

    def deny(
        self,
        dispatch_id: str,
        *,
        prompt_id: str,
        reason: str,
        retry_request: str | None = None,
        handle: str | None = None,
    ) -> OrcaCallResult:
        """Deny a worker's permission prompt with a reason while keeping the worker alive."""
        args = [
            "orchestration", "deny", "--environment", "local",
            "--dispatch", dispatch_id, "--prompt", prompt_id, "--reason", reason,
            *self._from_args(handle),
        ]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._invoke(args, allow_nonzero=True)

    def request_show(self, request_id: str) -> dict[str, Any]:
        args = ["orchestration", "request-show", "--environment", "local", "--request", request_id, "--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    # ── Structured Messaging & Decision Gates ────────────────────────────

    def send(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        run_id: str | None = None,
        msg_type: str = "status",
        payload: dict[str, Any] | None = None,
        retry_request: str | None = None,
        handle: str | None = None,
    ) -> dict[str, Any]:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", prefix="kapi-orca-body-", delete=False) as tf:
            tf.write(body)
            body_file = Path(tf.name)
        try:
            args = [
                "orchestration",
                "send",
                "--environment",
                "local",
                "--to",
                to,
                "--subject",
                subject,
                "--body-file",
                str(body_file),
                "--type",
                msg_type,
                *self._from_args(handle),
            ]
            if run_id:
                args += ["--run", run_id]
            if payload is not None:
                args += ["--payload", json.dumps(payload, ensure_ascii=True)]
            if retry_request:
                args += ["--retry-request", retry_request]
            args += ["--json", "--full"]
            return self._result_dict(self._invoke(args).data)
        finally:
            body_file.unlink(missing_ok=True)

    def check(self, *, run_id: str, peek: bool = False, types: list[str] | None = None, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "check", "--environment", "local", "--run", run_id, *self._from_args(handle)]
        if peek:
            args.append("--peek")
        if types:
            args += ["--types", ",".join(types)]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def reply(self, *, message_id: str, body: str, run_id: str | None = None, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", prefix="kapi-orca-reply-", delete=False) as tf:
            tf.write(body)
            body_file = Path(tf.name)
        try:
            args = ["orchestration", "reply", "--environment", "local", "--id", message_id, "--body-file", str(body_file), *self._from_args(handle)]
            if run_id:
                args += ["--run", run_id]
            if retry_request:
                args += ["--retry-request", retry_request]
            args += ["--json", "--full"]
            return self._result_dict(self._invoke(args).data)
        finally:
            body_file.unlink(missing_ok=True)

    def gate_create(self, *, orca_task_id: str, question: str, options: list[str], retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = [
            "orchestration",
            "gate-create",
            "--environment",
            "local",
            "--task",
            orca_task_id,
            "--question",
            question,
            "--options",
            json.dumps(list(options), ensure_ascii=False),
            *self._from_args(handle),
        ]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def gate_resolve(self, *, gate_id: str, resolution: str, retry_request: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "gate-resolve", "--environment", "local", "--id", gate_id, "--resolution", resolution, *self._from_args(handle)]
        if retry_request:
            args += ["--retry-request", retry_request]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)

    def gate_list(self, *, run_id: str, status: str | None = None, handle: str | None = None) -> dict[str, Any]:
        args = ["orchestration", "gate-list", "--environment", "local", "--run", run_id, *self._from_args(handle)]
        if status:
            args += ["--status", status]
        args += ["--json", "--full"]
        return self._result_dict(self._invoke(args).data)
