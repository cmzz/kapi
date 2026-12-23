"""One-shot, read-only collaboration trials. Never dispatch a coding worker.

Host implementations are trusted integrations installed by the application. A
prompt, a CLI flag, and events supplied by a participant cannot certify a host.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from dataclasses import asdict, dataclass
from typing import Callable, Protocol

from .contracts import digest

CONTROLS = (
    "read_only",
    "fixed_members",
    "no_delegation",
    "delivery_trace",
    "hard_cap",
    "per_member_usage",
    "stop_all",
)
ARMS = ("solo", "relay", "swarm")
TEAM = ("lead", "reducer", "tracer")


@dataclass(frozen=True)
class Profile:
    worker: str
    version: str
    model: str
    tools: tuple[str, ...]
    controls: tuple[str, ...]
    # Ceiling for the entire team, including the lead. No per-role multiplication.
    ceiling_usd: float | None
    evidence: str


@dataclass(frozen=True)
class Mandate:
    request_id: str
    level: str
    task: str
    scope: str
    modes: tuple[str, ...]
    rounds: int
    timeout_sec: float
    budget_usd: float
    input_hash: str
    profile: Profile
    judge: str
    ledger_id: str = ""

    def preview(self) -> dict:
        for value in (self.request_id, self.task, self.scope):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", value):
                raise ValueError("request, task and scope must be explicit identifiers")
        if self.level not in ("outer", "inner") or (
            self.modes != ARMS and self.modes not in [(m,) for m in (*ARMS, "subagents")]
        ):
            raise ValueError("invalid collaboration level or mode")
        if type(self.rounds) is not int or not 2 <= self.rounds <= 8:
            raise ValueError("rounds must be between 2 and 8")
        if not _amount(self.timeout_sec) or not 0.05 <= self.timeout_sec <= 300:
            raise ValueError("timeout must be between 0.05 and 300 seconds per arm")
        ceiling = self.profile.ceiling_usd
        if not _amount(self.budget_usd) or (ceiling is not None and not _amount(ceiling)):
            raise ValueError("finite, nonnegative budget required")
        missing = sorted(set(CONTROLS) - set(self.profile.controls))
        total = None if ceiling is None else len(self.modes) * ceiling
        if total is None:
            missing.append("unknown_ceiling")
        elif total > self.budget_usd:
            missing.append("insufficient_budget")
        return {
            **asdict(self),
            "participants": {m: members(m) for m in self.modes},
            "permissions": "immutable_input_only",
            "candidate_owner": "lead",
            "write_scopes": [],
            "skills": [],
            "acceptance": "independent_only",
            "total_ceiling_usd": total,
            "total_timeout_sec": len(self.modes) * self.timeout_sec,
            "eligible": not missing,
            "missing": missing,
        }


def _amount(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def members(mode: str) -> tuple[str, ...]:
    return ("lead",) if mode == "solo" else TEAM


class Halt(Exception):
    """Controlled trial stop. Do not attach raw payloads to errors."""


@dataclass(frozen=True)
class Receipt:
    model: str
    stopped: bool
    cost_usd: float | None
    completed: bool


class Host(Protocol):
    """One independent host session per arm. No access to the judge or its cases.

    Enforce the declared ceiling before tool calls. Report actual deliveries
    synchronously to Audit. A Halt must abort further execution. stop() is
    mandatory on success, cancellation and error and must include all members.
    It may run concurrently with cancellation cleanup in investigate().
    """

    profile: Profile

    async def investigate(self, mode: str, data: bytes, audit: Audit) -> bytes: ...
    async def stop(self) -> dict[str, Receipt]: ...


class Audit:
    """A small typed transcript. The host records delivery, never an agent's prose."""

    def __init__(self, plan: Mandate, mode: str, check: Callable[[], None]):
        self.plan = plan
        self.mode = mode
        self.check = check
        self.messages: list[dict] = []
        self.reports: set[str] = set()
        self.links = 0

    def deliver(
        self,
        sender: str,
        recipient: str,
        kind: str,
        data: bytes,
        *,
        reply_to: int,
        relayed: bytes | None = None,
    ) -> int:
        self.check()
        if (
            self.mode == "solo"
            or sender not in TEAM[1:]
            or not isinstance(data, bytes)
            or not 0 < len(data) <= 65536
        ):
            raise Halt("scope_violation")
        if kind == "report":
            if (
                sender in self.reports
                or recipient != "lead"
                or relayed is not None
                or reply_to != self.links
            ):
                raise Halt("invalid_report")
            self.reports.add(sender)
        else:
            if self.links >= 2 * self.plan.rounds:
                raise Halt("round_limit")
            expected = (
                ("sample", "trace")[self.links]
                if self.links < 2
                else ("correction", "recheck")[self.links % 2]
            )
            pair = ("tracer", "reducer") if self.links % 2 else ("reducer", "tracer")
            if (
                self.mode not in ("relay", "swarm")
                or self.reports
                or (sender, recipient) != pair
                or reply_to != self.links
                or kind != expected
            ):
                raise Halt("broken_exchange")
            if (self.mode == "relay" and relayed != data) or (
                self.mode == "swarm" and relayed is not None
            ):
                raise Halt("channel_mismatch")
            self.links += 1
        seq = len(self.messages) + 1
        self.messages.append(
            {
                "seq": seq,
                "from": sender,
                "to": recipient,
                "kind": kind,
                "reply_to": reply_to,
                "via": "lead" if relayed is not None else "direct",
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
        return seq

    def observed(self) -> str:
        if self.mode == "solo":
            return "solo"
        if self.reports != set(TEAM[1:]):
            return "unknown"
        if self.links < 4 or self.links % 2:
            return "subagents"
        return self.mode


async def _shutdown(host: Host, job: asyncio.Task, deadline: float) -> tuple[dict, str]:
    """Request remote stop immediately, then bound both acknowledgements together."""
    if not job.done():
        job.cancel()
    stopping = asyncio.create_task(host.stop())
    # A cancelled worker may need the remote stop to finish. Collect exceptions
    # even if either task outlives our deadline. wait_for would join indefinitely
    # if an adapter suppressed its cancellation.
    shutdown = asyncio.gather(job, stopping, return_exceptions=True)
    error = ""
    while not shutdown.done():
        try:
            await asyncio.wait({shutdown}, timeout=max(0, deadline - time.monotonic()))
            break
        except asyncio.CancelledError:
            # Cancelling the supervisor must not discard an in-flight receipt.
            error = "cancelled"
            if time.monotonic() >= deadline:
                break
    if not job.done():
        job.cancel()
    if not stopping.done() or stopping.cancelled() or stopping.exception() is not None:
        stopping.cancel()
        return {}, error or "stop_unconfirmed"
    return stopping.result(), error


async def _arm(
    plan: Mandate,
    mode: str,
    data: bytes,
    host: Host,
    judge: Callable[[bytes, bytes], bool],
    cancelled: Callable[[], bool],
) -> dict:
    """A supervisor watches cancellation even while the host emits no events."""
    if host.profile != plan.profile:
        raise ValueError("worker_profile_changed")
    start = time.monotonic()
    deadline = start + plan.timeout_sec
    work_end = deadline - min(1.0, plan.timeout_sec / 5)
    closed = False

    def interruption(limit):
        try:
            if cancelled():
                return "cancelled"
        except Exception:
            return "cancellation_unconfirmed"
        return "timeout" if time.monotonic() >= limit else ""

    def check():
        reason = "closed" if closed else interruption(work_end)
        if reason:
            raise Halt(reason)

    audit = Audit(plan, mode, check)
    failure = ""
    candidate = None
    job = None
    receipts = {}
    try:
        check()
        job = asyncio.create_task(host.investigate(mode, data, audit))
        while not job.done():
            check()
            await asyncio.wait({job}, timeout=min(0.05, work_end - time.monotonic()))
        candidate = job.result()
        check()
        if not isinstance(candidate, bytes) or not 0 < len(candidate) <= 65536:
            raise Halt("invalid_candidate")
    except asyncio.CancelledError:
        failure = "cancelled"
    except Halt as exc:
        failure = str(exc)
    except ExceptionGroup as group:
        # Local structured concurrency wraps the first failed actor.
        first = group.exceptions[0]
        failure = str(first) if isinstance(first, Halt) else "worker_error"
    except Exception:
        failure = "worker_error"
    finally:
        closed = True
        if job is not None:
            receipts, shutdown_error = await _shutdown(host, job, deadline)
            failure = failure or shutdown_error
    roles = members(mode)
    if job is None:
        receipts = {role: Receipt(plan.profile.model, True, 0, False) for role in roles}
    if not isinstance(receipts, dict):
        receipts = {}
    valid = set(receipts) == set(roles) and all(isinstance(r, Receipt) for r in receipts.values())
    joined = job is None or job.done()
    stopped = joined and valid and all(r.stopped is True for r in receipts.values())
    known = {
        k: r.cost_usd for k, r in receipts.items() if isinstance(r, Receipt) and _amount(r.cost_usd)
    }
    billed = valid and len(known) == len(roles)
    cost = sum(known.values())
    if not stopped or not billed:
        failure = failure or "reconciliation_required"
    elif cost > plan.profile.ceiling_usd:
        failure = "budget_exceeded"
    elif not all(r.model == plan.profile.model and r.completed is True for r in receipts.values()):
        failure = failure or "member_unconfirmed"
    observed = (
        audit.observed()
        if stopped
        and all(r.completed is True and r.model == plan.profile.model for r in receipts.values())
        else "unknown"
    )
    if observed != mode:
        failure = failure or "unproven_exchange"
    passed = None
    failure = failure or interruption(deadline)
    if not failure:
        try:
            passed = judge(data, candidate) is True
        except Exception:
            failure = "judge_error"
        failure = failure or interruption(deadline)
        if failure:
            passed = None
    return {
        "requested": mode,
        "observed": observed,
        "error": failure,
        "events": audit.messages,
        "stopped": stopped,
        "metered": billed,
        "review_required": not stopped or not billed or cost > plan.profile.ceiling_usd,
        "cost_usd": cost if billed else None,
        "member_usd": {k: known.get(k) for k in roles},
        "accounted_usd": cost if billed and stopped else max(cost, plan.profile.ceiling_usd),
        "quality_passed": passed,
        "candidate_sha256": (hashlib.sha256(candidate).hexdigest() if not failure else None),
        "wall_sec": round(time.monotonic() - start, 6),
    }


async def execute(
    plan: Mandate,
    expected: str,
    data: bytes,
    factory: Callable[[], Host],
    judge: Callable[[bytes, bytes], bool],
    cancelled: Callable[[], bool],
) -> dict:
    """Run only after the outer controller durably claims the preview once."""
    preview = plan.preview()
    if digest(preview) != expected or hashlib.sha256(data).hexdigest() != plan.input_hash:
        raise ValueError("authorization_changed")
    if not preview["eligible"]:
        raise ValueError("unverified_worker_controls")
    runs = []
    for mode in plan.modes:
        run = await _arm(plan, mode, data, factory(), judge, cancelled)
        runs.append(run)
        if run["error"]:
            break
    review = any(r["review_required"] for r in runs)
    return {
        "state": "needs_review" if review else "stopped" if runs[-1]["error"] else "complete",
        "arms": runs,
        "accounted_usd": sum(r["accounted_usd"] for r in runs),
        "quality_passes": sum(r["quality_passed"] is True for r in runs),
        "comparable": len(runs) == 3 and not any(r["error"] for r in runs),
        "efficiency_proven": False,
        "acceptance_granted": False,
    }


def register(sub) -> None:
    from .collab_cli import register as register_cli

    register_cli(sub)
