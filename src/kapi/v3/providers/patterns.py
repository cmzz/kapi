"""Seven cross-validated Meta-Harness patterns (T3 Code × MiniMax Code × Kapi).

1. Passive Capability Probe + Versioned ProviderSnapshot (zero MCP/hook cold boot)
2. Warm Retry Session Lineage with strict 9-field gate + cold-start control group
3. Structured Native Protocol / Effort / Schema normalization
4. Account-Quota (usage_limit) auto-recovery distinguishing provider_quota resetAt from bare 429
5. Fine-grained interruptible turn lifecycle + priority outbox lanes
6. Attempt-level hidden Git checkpoints (refs/kapi/checkpoints/..., recovery/forensics ONLY)
7. Deterministic inner-loop RunawayGuard (action/polling/result/error-family repeat detection)
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    ProviderCapabilities,
    ProviderSnapshot,
    RunawaySignal,
    UsageLimitInfo,
)

# ---------------------------------------------------------------------------
# Pattern 1: Passive Capability Probe + Versioned ProviderSnapshot
# ---------------------------------------------------------------------------

_SNAPSHOT_CACHE: dict[tuple[str, str, int, int], ProviderSnapshot] = {}


def _stat_fingerprint(binary_path: str) -> tuple[str, int, int]:
    try:
        st = os.stat(binary_path)
        raw = f"{binary_path}:{st.st_mtime_ns}:{st.st_size}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16], st.st_mtime_ns, st.st_size
    except OSError:
        return "missing", 0, 0


def probe_cli_snapshot(
    provider: str,
    binary: str,
    capabilities: ProviderCapabilities,
    *,
    ttl_sec: float = 300.0,
    version_args: tuple[str, ...] = ("--version",),
    help_args: tuple[str, ...] = ("--help",),
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    env: dict[str, str] | None = None,
) -> ProviderSnapshot:
    """Passively inspect CLI binary version & flags with zero MCP/hook startup."""
    now = time.time()
    resolved = shutil.which(binary) or (binary if Path(binary).is_file() else "")
    if not resolved:
        return ProviderSnapshot(
            provider=provider,
            binary_path="",
            binary_version="",
            instance_fingerprint="missing",
            capabilities=capabilities,
            auth_state="missing",
            quota_state="unknown",
            observed_at=now,
            expires_at=now + min(30.0, ttl_sec),
            provenance="passive_probe",
        )

    fp, mtime_ns, size = _stat_fingerprint(resolved)
    cache_key = (provider, resolved, mtime_ns, size)
    cached = _SNAPSHOT_CACHE.get(cache_key)
    if cached is not None and cached.is_fresh(now):
        return cached

    version_str = ""
    try:
        p_ver = runner(
            [resolved, *version_args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        out = (p_ver.stdout or p_ver.stderr or "").strip()
        if out:
            version_str = out.splitlines()[0].strip()[:120]
    except Exception:
        version_str = ""

    help_text = ""
    if help_args:
        try:
            p_help = runner(
                [resolved, *help_args],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                stdin=subprocess.DEVNULL,
                env=env,
            )
            help_text = (p_help.stdout or "") + "\n" + (p_help.stderr or "")
        except Exception:
            help_text = ""

    refined_caps = ProviderCapabilities(
        structured_stream=capabilities.structured_stream,
        json_schema=capabilities.json_schema or ("--json-schema" in help_text or "--output-schema" in help_text),
        effort_control=capabilities.effort_control or ("--effort" in help_text or "reasoningEffort" in help_text),
        session_resume=capabilities.session_resume or ("--resume" in help_text or "--session" in help_text),
        session_fork=capabilities.session_fork or ("--fork-session" in help_text or "fork" in help_text),
        interruptible=capabilities.interruptible,
        acp_transport=capabilities.acp_transport or ("acp" in help_text),
        app_server_transport=capabilities.app_server_transport or ("app-server" in help_text),
        subagent_control=capabilities.subagent_control or ("--subagents" in help_text or "--agents" in help_text),
        remote_environment=capabilities.remote_environment or ("--environment" in help_text),
    )

    snap = ProviderSnapshot(
        provider=provider,
        binary_path=resolved,
        binary_version=version_str or "unknown",
        instance_fingerprint=fp,
        capabilities=refined_caps,
        auth_state="unverified",
        quota_state="unknown",
        observed_at=now,
        expires_at=now + ttl_sec,
        provenance="passive_probe",
    )
    _SNAPSHOT_CACHE[cache_key] = snap
    return snap


# ---------------------------------------------------------------------------
# Pattern 2: Warm Retry Session Lineage + 9-Field Gate + Control Group
# ---------------------------------------------------------------------------

_PROVIDER_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS provider_sessions (
    session_key TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_instance TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    native_turn_id TEXT NOT NULL DEFAULT '',
    parent_attempt_id TEXT NOT NULL DEFAULT '',
    goal_revision INTEGER NOT NULL,
    base_commit TEXT NOT NULL,
    worktree_identity TEXT NOT NULL,
    permission_fingerprint TEXT NOT NULL,
    model_identity TEXT NOT NULL,
    retry_strategy TEXT NOT NULL DEFAULT 'cold_forced',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_provider_sessions_goal_task
    ON provider_sessions(goal_id, task_id, updated_at DESC);
"""

WARM_RETRY_REQUIRED_FIELDS = (
    "provider_instance",
    "native_session_id",
    "native_turn_id",
    "parent_attempt_id",
    "goal_revision",
    "base_commit",
    "worktree_identity",
    "permission_fingerprint",
    "model_identity",
)


def ensure_provider_sessions_table(conn: sqlite3.Connection) -> None:
    """Lazily create provider_sessions using conn.execute() so active transactions stay intact."""
    for stmt in _PROVIDER_SESSIONS_DDL.split(";"):
        s = stmt.strip()
        if s:
            conn.execute(s)


def record_provider_session(
    conn: sqlite3.Connection,
    *,
    goal_id: str,
    task_id: str,
    attempt_id: str,
    provider: str,
    provider_instance: str,
    native_session_id: str,
    native_turn_id: str = "",
    parent_attempt_id: str = "",
    goal_revision: int = 1,
    base_commit: str = "",
    worktree_identity: str = "",
    permission_fingerprint: str = "",
    model_identity: str = "",
    retry_strategy: str = "cold_forced",
    status: str = "active",
) -> dict[str, Any]:
    ensure_provider_sessions_table(conn)
    now = time.time()
    session_key = f"{goal_id}:{task_id}:{attempt_id}"
    conn.execute(
        """
        INSERT INTO provider_sessions (
            session_key, goal_id, task_id, attempt_id, provider, provider_instance,
            native_session_id, native_turn_id, parent_attempt_id, goal_revision,
            base_commit, worktree_identity, permission_fingerprint, model_identity,
            retry_strategy, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_key) DO UPDATE SET
            native_session_id=excluded.native_session_id,
            native_turn_id=excluded.native_turn_id,
            retry_strategy=excluded.retry_strategy,
            status=excluded.status,
            updated_at=excluded.updated_at
        """,
        (
            session_key, goal_id, task_id, attempt_id, provider, provider_instance,
            native_session_id, native_turn_id, parent_attempt_id, int(goal_revision),
            base_commit, worktree_identity, permission_fingerprint, model_identity,
            retry_strategy, status, now, now,
        ),
    )
    return {
        "session_key": session_key, "goal_id": goal_id, "task_id": task_id, "attempt_id": attempt_id,
        "provider": provider, "provider_instance": provider_instance, "native_session_id": native_session_id,
        "native_turn_id": native_turn_id, "parent_attempt_id": parent_attempt_id, "goal_revision": int(goal_revision),
        "base_commit": base_commit, "worktree_identity": worktree_identity,
        "permission_fingerprint": permission_fingerprint, "model_identity": model_identity,
        "retry_strategy": retry_strategy, "status": status,
    }


def latest_provider_session(
    conn: sqlite3.Connection,
    *,
    goal_id: str,
    task_id: str,
) -> dict[str, Any] | None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_sessions'").fetchone() is None:
        return None
    row = conn.execute(
        """
        SELECT * FROM provider_sessions
        WHERE goal_id = ? AND task_id = ?
        ORDER BY updated_at DESC, rowid DESC
        LIMIT 1
        """,
        (goal_id, task_id),
    ).fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [d[0] for d in conn.execute("SELECT * FROM provider_sessions LIMIT 0").description]
    return dict(zip(cols, row))


@dataclass(frozen=True)
class WarmRetryDecision:
    eligible: bool
    strategy: str  # warm_resume | warm_fork | cold_control | cold_forced
    native_session_id: str = ""
    native_turn_id: str = ""
    reason: str = ""
    mismatched_fields: tuple[str, ...] = field(default_factory=tuple)


def evaluate_warm_retry_eligibility(
    prior: dict[str, Any] | None,
    *,
    current_context: dict[str, Any],
    prefer_fork: bool = False,
    control_rate: float = 0.0,
    sampling_seed: str = "",
) -> WarmRetryDecision:
    """Enforce the strict 9-field gate before allowing Warm Retry, plus A/B cold control."""
    if not prior:
        return WarmRetryDecision(False, "cold_forced", reason="no_prior_session")

    mismatches: list[str] = []
    # Required non-empty identity fields on prior session
    for req_field in ("provider_instance", "native_session_id", "native_turn_id", "attempt_id"):
        if not str(prior.get(req_field) or "").strip():
            mismatches.append(f"missing_prior:{req_field}")

    # Strict equality fields between prior session and current retry attempt
    for eq_field in (
        "provider_instance",
        "goal_revision",
        "base_commit",
        "worktree_identity",
        "permission_fingerprint",
        "model_identity",
    ):
        prev_v = prior.get(eq_field)
        curr_v = current_context.get(eq_field)
        if prev_v in (None, "") or curr_v in (None, "") or str(prev_v) != str(curr_v):
            mismatches.append(eq_field)

    expected_parent = str(current_context.get("parent_attempt_id") or "").strip()
    prior_attempt = str(prior.get("attempt_id") or "").strip()
    if not expected_parent or (prior_attempt and expected_parent != prior_attempt):
        mismatches.append("parent_attempt_id")

    if mismatches:
        return WarmRetryDecision(
            False,
            "cold_forced",
            reason="gate_mismatch:" + ",".join(mismatches),
            mismatched_fields=tuple(mismatches),
        )

    # Deterministic cold-start control-group sampling for A/B empirical validation
    clamped_rate = max(0.0, min(1.0, float(control_rate)))
    if clamped_rate > 0.0:
        seed = sampling_seed or f"{prior.get('goal_id')}:{prior.get('task_id')}:{expected_parent}"
        bucket = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
        if bucket < clamped_rate:
            return WarmRetryDecision(
                False,
                "cold_control",
                reason=f"sampled_cold_control(rate={clamped_rate:.2f})",
            )

    strategy = "warm_fork" if prefer_fork else "warm_resume"
    return WarmRetryDecision(
        True,
        strategy,
        native_session_id=str(prior["native_session_id"]),
        native_turn_id=str(prior.get("native_turn_id") or ""),
        reason="all_9_fields_verified",
    )


def warm_retry_telemetry_summary(conn: sqlite3.Connection, goal_id: str) -> dict[str, int]:
    ensure_provider_sessions_table(conn)
    counts = {"warm_resume": 0, "warm_fork": 0, "cold_control": 0, "cold_forced": 0}
    rows = conn.execute(
        "SELECT retry_strategy, COUNT(*) FROM provider_sessions WHERE goal_id = ? GROUP BY retry_strategy",
        (goal_id,),
    ).fetchall()
    for strat, cnt in rows:
        if strat in counts:
            counts[strat] = int(cnt)
    return counts


# ---------------------------------------------------------------------------
# Pattern 4: Account-Quota (usage_limit) Auto-Recovery vs Bare 429
# ---------------------------------------------------------------------------

MAX_AUTO_QUOTA_WAIT_SEC = 8 * 24 * 3600  # 8 days max sanity cap

_ISO_TS_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))\b"
)
_EPOCH_RESET_RE = re.compile(
    r"(?:reset[_\s-]?at|resets[_\s-]?at|retry[_\s-]?at)\s*[:=]\s*(\d{10,13})\b",
    re.IGNORECASE,
)
_QUOTA_SIGNAL_RE = re.compile(
    r"\b(?:usage[_\s-]?limit|account[_\s-]?quota|plan[_\s-]?limit|quota[_\s-]?exceeded|weekly[_\s-]?limit|session[_\s-]?limit|resets?\s+at)\b",
    re.IGNORECASE,
)
_BARE_429_RE = re.compile(
    r"\b(?:429|too\s+many\s+requests|rate[_\s-]?limit(?:ed)?)\b",
    re.IGNORECASE,
)


def _parse_reset_timestamp(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            v = float(raw)
        except OverflowError:
            return None
        if not math.isfinite(v):
            return None
        v = v / 1000.0 if v > 1e12 else v
        return v if v > 1_000_000_000 else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.isascii() and s.isdigit():
            try:
                return _parse_reset_timestamp(int(s))
            except (ValueError, OverflowError):
                return None
        try:
            ts = _dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s).timestamp()
            return ts if math.isfinite(ts) else None
        except (ValueError, OverflowError):
            return None
    return None


def classify_usage_limit(
    error_text: str,
    payload: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> UsageLimitInfo:
    """Strictly distinguish structured provider_quota (with valid future resetAt <= 8d) from bare 429."""
    t_now = time.time() if now is None else now
    text = str(error_text or "")
    reset_at: float | None = None
    is_quota = False

    if isinstance(payload, dict):
        for obj in (payload, payload.get("error"), payload.get("item"), payload.get("data")):
            if not isinstance(obj, dict):
                continue
            for ck in ("type", "code", "error_code", "error_type"):
                cv = str(obj.get(ck) or "").lower()
                if any(tok in cv for tok in ("usage_limit", "quota", "plan_limit")):
                    is_quota = True
            for k in ("resetAt", "reset_at", "resetsAt", "resets_at", "quota_reset_at"):
                if reset_at is None and k in obj:
                    reset_at = _parse_reset_timestamp(obj[k])

    if not is_quota and _QUOTA_SIGNAL_RE.search(text):
        is_quota = True

    if reset_at is None:
        m_iso = _ISO_TS_RE.search(text)
        if m_iso:
            reset_at = _parse_reset_timestamp(m_iso.group(1))
    if reset_at is None:
        m_ep = _EPOCH_RESET_RE.search(text)
        if m_ep:
            reset_at = _parse_reset_timestamp(m_ep.group(1))

    if is_quota:
        if reset_at is not None:
            delta = reset_at - t_now
            if 0 < delta <= MAX_AUTO_QUOTA_WAIT_SEC:
                return UsageLimitInfo(
                    kind="provider_quota",
                    auto_resumable=True,
                    reset_at=reset_at,
                    wait_kind="quota",
                    reason=f"provider_quota_reset_in_{int(delta)}s",
                )
            return UsageLimitInfo(
                kind="provider_quota",
                auto_resumable=False,
                reset_at=reset_at,
                wait_kind="",
                reason="reset_at_out_of_window",
            )
        return UsageLimitInfo(
            kind="provider_quota",
            auto_resumable=False,
            reset_at=None,
            wait_kind="",
            reason="missing_reset_at",
        )

    if _BARE_429_RE.search(text):
        return UsageLimitInfo(
            kind="rate_limit_429",
            auto_resumable=False,
            reset_at=reset_at,
            wait_kind="",
            reason="bare_429_not_auto_resumable",
        )

    return UsageLimitInfo(kind="none", auto_resumable=False, reason="not_a_usage_limit")


# ---------------------------------------------------------------------------
# Pattern 5: Fine-Grained Interruptible Turn Lifecycle + Outbox Priority Lanes
# ---------------------------------------------------------------------------

VALID_TURN_STATES = (
    "idle",
    "starting",
    "streaming",
    "tool_running",
    "awaiting_decision",
    "interrupting",
    "completed",
    "interrupted",
    "failed",
)

OUTBOX_LANE_PRIORITY = {
    "control": 0,   # interrupts, kill, pause, lease-loss
    "approval": 1,  # human-in-the-loop decisions & proposals
    "progress": 2,  # streaming milestones, digest deltas
}


@dataclass
class TurnLifecycle:
    """Explicit state machine for an interruptible NativeWorker turn."""

    state: str = "idle"
    history: list[tuple[float, str, str]] = field(default_factory=list)

    def transition(self, next_state: str, detail: str = "") -> str:
        if next_state not in VALID_TURN_STATES:
            raise ValueError(f"invalid turn state: {next_state!r}")
        self.state = next_state
        self.history.append((time.time(), next_state, detail))
        return self.state


def prioritize_outbox_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order outbox messages strictly by lane priority (control > approval > progress)."""
    return sorted(
        messages,
        key=lambda m: (
            OUTBOX_LANE_PRIORITY.get(str(m.get("lane") or "progress"), 2),
            float(m.get("created_at") or 0.0),
        ),
    )


# ---------------------------------------------------------------------------
# Pattern 6: Attempt-Level Hidden Git Checkpoints (Recovery/Forensics ONLY)
# ---------------------------------------------------------------------------

CHECKPOINT_REF_PREFIX = "refs/kapi/checkpoints"


def _sanitize_ref_token(tok: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", tok.strip()) or "unknown"


def create_attempt_checkpoint(
    worktree_path: Path,
    *,
    goal_id: str,
    attempt_id: str,
    message: str = "",
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Snapshot worktree state to a hidden Git ref without mutating HEAD or user index.

    Strictly for crash recovery and forensics — NEVER accepted as an OracleReceipt.
    When ``commit_sha`` is already a sealed clean commit, update the hidden ref directly
    in a single fast ``git update-ref`` call instead of rebuilding a temporary index.
    """
    wt = Path(worktree_path).resolve()
    ref_name = f"{CHECKPOINT_REF_PREFIX}/{_sanitize_ref_token(goal_id)}/{_sanitize_ref_token(attempt_id)}"
    if commit_sha and commit_sha != "no-git-commit":
        subprocess.run(["git", "-C", str(wt), "update-ref", ref_name, commit_sha], capture_output=True, check=True)
        return {"ok": True, "ref": ref_name, "commit_sha": commit_sha, "tree_sha": "", "parent_sha": commit_sha, "oracle_valid": False}
    head_proc = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    parent_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

    tmp_index = wt / ".git"
    # Use a temporary GIT_INDEX_FILE so the real worktree index is NEVER modified
    import tempfile

    fd, tmp_idx_path = tempfile.mkstemp(prefix="kapi-ckpt-idx-")
    os.close(fd)
    Path(tmp_idx_path).unlink(missing_ok=True)
    env = {**os.environ, "GIT_INDEX_FILE": tmp_idx_path}
    try:
        if parent_sha:
            subprocess.run(
                ["git", "-C", str(wt), "read-tree", parent_sha],
                env=env,
                capture_output=True,
                check=True,
            )
        ls_proc = subprocess.run(
            ["git", "-C", str(wt), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            env=env,
            capture_output=True,
            check=True,
        )
        if ls_proc.stdout:
            subprocess.run(
                ["git", "-C", str(wt), "update-index", "--add", "--remove", "-z", "--stdin"],
                input=ls_proc.stdout,
                env=env,
                capture_output=True,
                check=True,
            )
        tree_sha = subprocess.run(
            ["git", "-C", str(wt), "write-tree"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        commit_cmd = ["git", "-c", "commit.gpgsign=false", "-C", str(wt), "commit-tree", tree_sha]
        if parent_sha:
            commit_cmd += ["-p", parent_sha]
        commit_msg = message or f"kapi checkpoint {goal_id} {attempt_id}"
        commit_sha = subprocess.run(
            commit_cmd,
            input=commit_msg,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(wt), "update-ref", ref_name, commit_sha],
            capture_output=True,
            check=True,
        )
        return {
            "ok": True,
            "ref": ref_name,
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
            "parent_sha": parent_sha,
            "oracle_valid": False,  # Explicit invariant: checkpoints are NEVER verification proof
        }
    finally:
        Path(tmp_idx_path).unlink(missing_ok=True)


def list_attempt_checkpoints(repo_root: Path, goal_id: str) -> list[dict[str, str]]:
    prefix = f"{CHECKPOINT_REF_PREFIX}/{_sanitize_ref_token(goal_id)}/"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "for-each-ref", "--format=%(refname) %(objectname)", prefix],
        capture_output=True,
        text=True,
        check=False,
    )
    out: list[dict[str, str]] = []
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            parts = line.strip().split(" ", 1)
            if len(parts) == 2:
                out.append({"ref": parts[0], "commit_sha": parts[1]})
    return out


# ---------------------------------------------------------------------------
# Pattern 7: Deterministic Inner-Loop RunawayGuard
# ---------------------------------------------------------------------------


class RunawayGuard:
    """Sliding-window detector for inner-loop agent thrashing (MiniMax Code / Kapi v2)."""

    def __init__(
        self,
        *,
        window_size: int = 20,
        action_threshold: int = 3,
        polling_threshold: int = 4,
        result_threshold: int = 3,
        error_family_threshold: int = 4,
    ) -> None:
        self.action_threshold = max(2, action_threshold)
        self.polling_threshold = max(2, polling_threshold)
        self.result_threshold = max(2, result_threshold)
        self.error_family_threshold = max(2, error_family_threshold)
        self._actions: deque[str] = deque(maxlen=window_size)
        self._polls: deque[str] = deque(maxlen=window_size)
        self._results: deque[str] = deque(maxlen=window_size)
        self._error_families: deque[str] = deque(maxlen=window_size)

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]

    @staticmethod
    def _error_family(error_text: str) -> str:
        norm = re.sub(r"\b0x[0-9a-fA-F]+\b|\b\d+\b", "<N>", (error_text or "").strip().lower())
        norm = re.sub(r"\s+", " ", norm)[:160]
        return norm

    def record_action(
        self,
        tool_name: str,
        arguments: Any,
        *,
        is_polling: bool = False,
    ) -> RunawaySignal | None:
        canon = json.dumps({"tool": tool_name, "args": arguments}, sort_keys=True, default=str)
        sig = self._digest(canon)
        self._actions.append(sig)
        if is_polling or tool_name.lower() in ("sleep", "wait", "poll", "status", "check_status"):
            self._polls.append(tool_name.lower())
            poll_streak = 0
            for item in reversed(self._polls):
                if item == tool_name.lower():
                    poll_streak += 1
                else:
                    break
            if poll_streak >= self.polling_threshold:
                return RunawaySignal(
                    kind="polling_repeat",
                    count=poll_streak,
                    threshold=self.polling_threshold,
                    signature=tool_name.lower(),
                    detail=f"repeated polling tool {tool_name!r} {poll_streak} times consecutively",
                )
        action_count = sum(1 for x in self._actions if x == sig)
        if action_count >= self.action_threshold:
            return RunawaySignal(
                kind="exact_action_repeat",
                count=action_count,
                threshold=self.action_threshold,
                signature=sig,
                detail=f"identical tool invocation {tool_name!r} repeated {action_count} times",
            )
        return None

    def record_result(self, output_text: str, *, error_text: str = "") -> RunawaySignal | None:
        if output_text:
            rsig = self._digest(output_text.strip()[:2048])
            self._results.append(rsig)
            rcount = sum(1 for x in self._results if x == rsig)
            if rcount >= self.result_threshold:
                return RunawaySignal(
                    kind="exact_result_repeat",
                    count=rcount,
                    threshold=self.result_threshold,
                    signature=rsig,
                    detail=f"identical non-progress tool output repeated {rcount} times",
                )
        if error_text:
            fam = self._error_family(error_text)
            if fam:
                self._error_families.append(fam)
                ecount = sum(1 for x in self._error_families if x == fam)
                if ecount >= self.error_family_threshold:
                    return RunawaySignal(
                        kind="same_error_family",
                        count=ecount,
                        threshold=self.error_family_threshold,
                        signature=self._digest(fam),
                        detail=f"same error family repeated {ecount} times: {fam[:80]}",
                    )
        return None
