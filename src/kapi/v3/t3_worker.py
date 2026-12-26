"""T3 host threads. Never resend a launch if acceptance is uncertain."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from .router import (
    ExecutionResult,
    ModelProfile,
    _scrubbed_worker_env,
    profile_fingerprint,
)


def _save(path: Path, data: dict, *, initial: bool = False) -> None:
    """Exclusive durable intent, then atomic replacement of the correlated response."""
    filename = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            filename = f.name
            json.dump(data, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        if initial:
            os.link(filename, path)
        else:
            os.replace(filename, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if filename:
            Path(filename).unlink(missing_ok=True)


def run_thread(
    profile: ModelProfile,
    *,
    cwd: Path,
    attempt_id: str,
    session_path: Path | None,
    prompt: str | None,
    timeout_sec: float,
    max_budget_usd: float | None,
    runner: Callable = subprocess.run,
    resume_session_id: str | None = None,
    retry_strategy: str | None = None,
) -> ExecutionResult:
    if not session_path or session_path.resolve().is_relative_to(cwd.resolve()):
        return ExecutionResult(
            False,
            "",
            1,
            profile.name,
            profile.model,
            error="thread_missing_binding",
            dispatched=False,
        )
    session_path.parent.mkdir(parents=True, exist_ok=True)
    with session_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ExecutionResult(
                False,
                "",
                1,
                profile.name,
                profile.model,
                error="thread_busy",
                uncertain=True,
            )
        return _run_locked(
            profile,
            cwd=cwd,
            attempt_id=attempt_id,
            session_path=session_path,
            prompt=prompt,
            timeout_sec=timeout_sec,
            max_budget_usd=max_budget_usd,
            runner=runner,
            resume_session_id=resume_session_id,
            retry_strategy=retry_strategy,
        )


def _run_locked(
    profile: ModelProfile,
    *,
    cwd: Path,
    attempt_id: str,
    session_path: Path | None,
    prompt: str | None,
    timeout_sec: float,
    max_budget_usd: float | None,
    runner: Callable = subprocess.run,
    resume_session_id: str | None = None,
    retry_strategy: str | None = None,
) -> ExecutionResult:
    """Register only the isolated workspace, pin the T3 project id, then start/poll.

    T3 maps an unregistered worktree to the main project. Never launch by path.
    A disconnected launch cannot be distinguished from a lost acknowledgment.
    """
    deadline = time.monotonic() + timeout_sec
    thread_id = ""
    run_id = ""
    eff_strategy = ""

    def result(error="", *, uncertain=False, dispatched=True, output=""):
        return ExecutionResult(
            not error,
            output,
            1 if error else 0,
            profile.name,
            profile.model,
            actual_usd=None if dispatched else 0.0,
            error=error,
            dispatched=dispatched,
            uncertain=uncertain,
            session_id=thread_id,
            turn_id=run_id,
            usage_source="reserved",
            actual_retry_strategy=eff_strategy,
        )

    def invoke(*args: str, text: str | None = None):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        proc = runner(
            [profile.cli_bin, *args],
            cwd=str(cwd),
            input=text,
            capture_output=True,
            timeout=min(30, left),
            text=True,
            check=False,
            env=_scrubbed_worker_env(profile),
        )
        if proc.returncode:
            raise RuntimeError
        return proc.stdout.strip()

    if (
        not attempt_id
        or not session_path
        or session_path.resolve().is_relative_to(cwd.resolve())
        or not profile.provider
        or not profile.model
        or not profile.cli_bin
    ):
        return result("thread_missing_binding", dispatched=False)
    if prompt is not None and (
        max_budget_usd is None
        or not math.isfinite(max_budget_usd)
        or max_budget_usd <= 0
    ):
        return result("thread_requires_soft_reservation", dispatched=False)
    binding = {
        "attempt": attempt_id,
        "cwd": str(cwd.resolve()),
        "profile": profile_fingerprint(profile),
    }
    active = session_path.exists() or prompt is None
    try:
        if active:
            if not session_path.is_file() or session_path.is_symlink():
                return result("thread_missing_intent", uncertain=True)
            record = json.loads(session_path.read_text())
            if not isinstance(record, dict) or any(
                record.get(k) != v for k, v in binding.items()
            ):
                return result("thread_identity_changed", uncertain=True)
        else:
            # Both status and project add can succeed with the server offline.
            # Require a server-backed read for this project before recording intent.
            created = invoke(
                "project", "add", str(cwd.resolve()), "--title", "kapi-" + attempt_id
            )
            match = re.search(
                r"Added project ([a-zA-Z0-9_-]+) \([^\n]+\) at (.+)\.$", created
            )
            if not match or Path(match[2]).resolve() != cwd.resolve():
                return result("thread_project_unconfirmed", dispatched=False)
            record = dict(binding, project=match[1])
            threads = json.loads(
                invoke("thread", "list", "--project", match[1], "--json")
            )
            if not isinstance(threads, list):
                return result("thread_service_unavailable", dispatched=False)
            _save(session_path, record, initial=True)
            active = True
            warm_t3 = False
            if (
                resume_session_id
                and retry_strategy == "warm_resume"
                and re.fullmatch(r"(?:mcp:)?[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", str(resume_session_id))
            ):
                # Verify existing thread belongs to this exact registered project/worktree/model/provider BEFORE sending!
                try:
                    pre = json.loads(invoke("thread", "show", str(resume_session_id), "--json"))
                    pth = pre.get("thread") if isinstance(pre, dict) else None
                    if (
                        isinstance(pth, dict)
                        and pth.get("threadId") == str(resume_session_id)
                        and pth.get("projectId") == record["project"]
                        and pth.get("model") == profile.model
                        and pth.get("providerInstanceId") == profile.provider
                        and isinstance(pth.get("worktreePath"), str)
                        and bool(pth["worktreePath"].strip())
                        and Path(pth["worktreePath"]).resolve() == cwd.resolve()
                    ):
                        warm_t3 = True
                except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError, TypeError):
                    warm_t3 = False
            if warm_t3:
                eff_strategy = "warm_resume"
                launched = json.loads(
                    invoke("thread", "send", "--thread", str(resume_session_id), "-", "--json", text=prompt)
                )
            else:
                eff_strategy = "cold_forced" if retry_strategy == "warm_resume" else (retry_strategy or "")
                launched = json.loads(
                    invoke(
                        "thread",
                        "start",
                        record["project"],
                        "-",
                        "--provider",
                        profile.provider,
                        "--model",
                        profile.model,
                        "--title",
                        "kapi-" + attempt_id,
                        "--json",
                        text=prompt,
                    )
                )
            if (
                not isinstance(launched, dict)
                or launched.get("projectId") != record["project"]
            ):
                return result("thread_project_mismatch", uncertain=True)
            resp_tid = launched.get("threadId")
            if warm_t3 and resp_tid is not None and resp_tid != str(resume_session_id):
                return result("thread_identity_changed", uncertain=True)
            record.update(thread=str(resume_session_id) if warm_t3 else resp_tid, run=launched.get("runId"), retry_strategy=eff_strategy)
            _save(session_path, record)
        thread_id = record.get("thread")
        run_id = str(record.get("run") or "")
        eff_strategy = str(record.get("retry_strategy") or eff_strategy)
        # T3's native CLI returns an mcp:<uuid> thread id. Keep it opaque,
        # preserving the prefix on every query, and reject option-like ids.
        if (
            not isinstance(thread_id, str)
            or not re.fullmatch(r"(?:mcp:)?[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", thread_id)
            or not isinstance(record.get("run"), str)
            or not record["run"]
        ):
            return result("thread_acceptance_unknown", uncertain=True)
        while True:
            shown = json.loads(invoke("thread", "show", thread_id, "--json"))
            thread = shown["thread"]
            if (
                thread["threadId"] != thread_id
                or thread["projectId"] != record["project"]
                or thread["model"] != profile.model
                or thread["providerInstanceId"] != profile.provider
                or (
                    thread.get("worktreePath")
                    and Path(thread["worktreePath"]).resolve() != cwd.resolve()
                )
                or (
                    thread.get("latestRunId") and thread["latestRunId"] != record["run"]
                )
                or (
                    thread.get("activeRunId") and thread["activeRunId"] != record["run"]
                )
            ):
                return result("thread_identity_changed", uncertain=True)
            state = thread.get("status")
            if state in ("interrupted", "cancelled", "stopped"):
                # Native Stop ends the run without attesting to any edits already
                # applied. Keep the worktree and charge the reservation on review.
                return result("thread_" + state, uncertain=True)
            if (
                thread.get("waitingForInput")
                or thread.get("pendingRequestCount")
                or state == "waiting"
            ):
                return result("thread_needs_input", uncertain=True)
            if state == "completed":
                replies = [
                    m["text"]
                    for m in shown["messages"]
                    if m.get("role") == "assistant"
                    and m.get("runId") == thread.get("latestRunId")
                ]
                if (
                    not replies
                    or thread.get("latestRunId") != record["run"]
                    or thread.get("activeRunId")
                    or shown.get("error")
                ):
                    return result("thread_completion_unconfirmed", uncertain=True)
                return result(output=replies[-1])
            if state in ("failed", "error"):
                return result("thread_" + state)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return result(
            "thread_status_unknown" if active else "thread_service_unavailable",
            dispatched=active,
            uncertain=active,
        )
