"""Pure-stdlib JSON-RPC 2.0 bidirectional stdio transports (ACP & Codex app-server).

Zero external dependencies:
- ``AcpStdioClient``: Agent Client Protocol over NDJSON stdio (`agy acp`, `@minimax-ai/code-acp`)
  supporting `initialize`, `session/new`, `session/load`, `session/resume`, `session/prompt`,
  `session/cancel`, and `_meta` passthrough.
- ``CodexAppServerClient``: Codex persistent app-server JSON-RPC client (`codex app-server`)
  supporting `thread/start`, `thread/resume`, `thread/fork`, `turn/start` (with explicit
  `reasoning_effort`), and `turn/interrupt`.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import time
from pathlib import Path
from typing import Any, Callable


class JsonRpcTransportError(RuntimeError):
    """Raised on JSON-RPC protocol or stdio transport failure."""

    def __init__(self, message: str, *, code: int | str = -32000, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _StdioJsonRpcBase:
    """Line-delimited JSON-RPC 2.0 client over a subprocess stdin/stdout pipe."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        popen_fn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.argv = list(argv)
        self.cwd = str(cwd) if cwd else None
        self.env = env
        self._popen_fn = popen_fn
        self._proc: Any = None
        self._next_id = 0
        self._rx_buf = bytearray()
        self.notifications: list[dict[str, Any]] = []

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = self._popen_fn(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=self.cwd,
            env=self.env,
            bufsize=1,
            start_new_session=True,
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def __enter__(self) -> "_StdioJsonRpcBase":
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise JsonRpcTransportError("transport not started")
        frame: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            frame["params"] = params
        self._proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _send_frame(self, frame: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise JsonRpcTransportError("transport not started")
        self._proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def _readline_with_deadline(self, deadline: float | None) -> str:
        stdout = self._proc.stdout
        fd: int | None = None
        if hasattr(stdout, "fileno"):
            try:
                fd = int(stdout.fileno())
            except (OSError, ValueError, TypeError):
                fd = None
        if fd is None:
            return stdout.readline()
        while True:
            nl = self._rx_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._rx_buf[: nl + 1])
                del self._rx_buf[: nl + 1]
                return line.decode("utf-8", errors="replace")
            timeout: float | None = None
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise JsonRpcTransportError("timeout waiting for JSON-RPC response", code=-32001)
                timeout = rem
            rlist, _, _ = select.select([fd], [], [], timeout)
            if not rlist:
                raise JsonRpcTransportError("timeout waiting for JSON-RPC response", code=-32001)
            chunk = os.read(fd, 4096)
            if not chunk:
                if self._rx_buf:
                    line = bytes(self._rx_buf)
                    self._rx_buf.clear()
                    return line.decode("utf-8", errors="replace")
                return ""
            self._rx_buf.extend(chunk)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
        on_server_request: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        timeout_sec: float | None = 60.0,
    ) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise JsonRpcTransportError("transport not started")
        self._next_id += 1
        req_id = self._next_id
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        self._send_frame(frame)
        deadline = (time.monotonic() + float(timeout_sec)) if (timeout_sec and timeout_sec > 0) else None

        while True:
            if deadline is not None and time.monotonic() > deadline:
                raise JsonRpcTransportError(f"timeout waiting for JSON-RPC response to {method}", code=-32001)
            raw = self._readline_with_deadline(deadline)
            if raw == "":
                raise JsonRpcTransportError(f"EOF waiting for JSON-RPC response to {method}")
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            # Server-initiated JSON-RPC request vs notification (ALWAYS has "method")
            if "method" in msg:
                srv_id = msg.get("id")
                if srv_id is None:
                    self.notifications.append(msg)
                    if on_notification is not None:
                        on_notification(msg)
                    continue
                # Bidirectional server request (e.g., ACP permission prompt): reply so peer never deadlocks!
                if on_server_request is not None:
                    try:
                        reply_result = on_server_request(msg)
                        self._send_frame({"jsonrpc": "2.0", "id": srv_id, "result": reply_result})
                    except Exception as exc:
                        self._send_frame(
                            {"jsonrpc": "2.0", "id": srv_id, "error": {"code": -32000, "message": str(exc)}}
                        )
                else:
                    self._send_frame(
                        {
                            "jsonrpc": "2.0",
                            "id": srv_id,
                            "error": {"code": -32601, "message": f"server request not handled: {msg.get('method')}"},
                        }
                    )
                continue

            # Only actual responses (containing "result" or "error" and matching req_id) resolve this call
            if msg.get("id") != req_id or ("result" not in msg and "error" not in msg):
                continue
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                if isinstance(err, dict):
                    raise JsonRpcTransportError(
                        str(err.get("message") or "rpc error"),
                        code=err.get("code", -32000),
                        data=err.get("data"),
                    )
                raise JsonRpcTransportError(str(err))
            res = msg.get("result")
            return res if isinstance(res, dict) else {"value": res}


class AcpStdioClient(_StdioJsonRpcBase):
    """Agent Client Protocol (ACP) stdio client for `agy acp` and `@minimax-ai/code-acp`."""

    def initialize(
        self,
        *,
        client_name: str = "kapi",
        client_version: str = "2.0.0",
        protocol_version: int = 1,
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "clientInfo": {"name": client_name, "version": client_version},
                "clientCapabilities": capabilities or {},
            },
        )

    def session_new(
        self,
        *,
        cwd: Path,
        mcp_servers: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"cwd": str(cwd), "mcpServers": mcp_servers or []}
        if meta:
            params["_meta"] = meta
        return self.request("session/new", params)

    def session_load(self, *, session_id: str, cwd: Path, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"sessionId": session_id, "cwd": str(cwd)}
        if meta:
            params["_meta"] = meta
        return self.request("session/load", params)

    def session_resume(self, *, session_id: str, cwd: Path, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"sessionId": session_id, "cwd": str(cwd)}
        if meta:
            params["_meta"] = meta
        return self.request("session/resume", params)

    def session_prompt(
        self,
        *,
        session_id: str,
        prompt: str,
        meta: dict[str, Any] | None = None,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": prompt}],
        }
        if meta:
            params["_meta"] = meta
        return self.request("session/prompt", params, on_notification=on_notification)

    def session_cancel(self, *, session_id: str) -> None:
        self.notify("session/cancel", {"sessionId": session_id})


class CodexAppServerClient(_StdioJsonRpcBase):
    """Codex persistent app-server JSON-RPC client (`codex app-server`)."""

    def thread_start(
        self,
        *,
        cwd: Path,
        model: str = "",
        sandbox: str = "workspace-write",
        approval_policy: str = "never",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": str(cwd),
            "sandbox": sandbox,
            "approvalPolicy": approval_policy,
        }
        if model:
            params["model"] = model
        return self.request("thread/start", params)

    def thread_resume(self, *, thread_id: str, cwd: Path | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id}
        if cwd is not None:
            params["cwd"] = str(cwd)
        return self.request("thread/resume", params)

    def thread_fork(self, *, thread_id: str, cwd: Path | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id}
        if cwd is not None:
            params["cwd"] = str(cwd)
        return self.request("thread/fork", params)

    def turn_start(
        self,
        *,
        thread_id: str,
        prompt: str,
        reasoning_effort: str = "",
        output_schema: dict[str, Any] | None = None,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if reasoning_effort:
            params["reasoningEffort"] = reasoning_effort
        if output_schema is not None:
            params["outputSchema"] = output_schema
        return self.request("turn/start", params, on_notification=on_notification)

    def turn_interrupt(self, *, thread_id: str, turn_id: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id}
        if turn_id:
            params["turnId"] = turn_id
        return self.request("turn/interrupt", params)
