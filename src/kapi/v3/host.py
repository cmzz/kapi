"""Host-specific authorization and audit. Scheduling remains with the daemon."""

from __future__ import annotations

from .. import _legacy

from collections.abc import Mapping
import math
import os
import platform
import shutil
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from . import contracts, router
from .store import ConflictError, NotFoundError, KapiStore

HOSTS = ("cli", "codex", "claude", "agy", "kimi", "orca", "mobile")
HOST_CHOICES = ("auto", *HOSTS)

_HOST_ENV_SIGNALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("agy", ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_SESSION_ID", "ANTIGRAVITY_AGENT", "AGY_CONVERSATION_ID", "AGY_SESSION_ID")),
    ("claude", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")),
    ("codex", ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX")),
    ("kimi", ("KIMI_CLI", "KIMI_SESSION_ID")),
)


def _resolve_orca_exe_from_env(env: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(executable, source_category)`` without exposing raw env overrides."""
    override = (env.get("ORCA_CLI_COMMAND") or "").strip()
    if override:
        return override, "custom"
    if (env.get("ORCA_DEV_REPO_ROOT") or "").strip():
        return "orca-dev", "orca-dev"
    if platform.system().lower() == "linux" and not (env.get("ORCA_TERMINAL_HANDLE") or "").strip():
        return "orca-ide", "orca-ide"
    return "orca", "default"


def detect_environment(
    env: Mapping[str, str] | None = None,
    *,
    which_fn=shutil.which,
) -> dict:
    """Read-only host/runtime environment probe.

    Never mutates state, never runs external CLIs, and never leaks env var values.
    Reports ``automatic_runtime_switch = True`` when a live Orca terminal and CLI
    are available for ``--runtime auto`` effectiveness-first activation.
    """
    src = os.environ if env is None else env
    signals: list[str] = []

    orca_handle_present = bool((src.get("ORCA_TERMINAL_HANDLE") or "").strip())
    if orca_handle_present:
        signals.append("ORCA_TERMINAL_HANDLE")

    inner_host: str | None = None
    for host_name, keys in _HOST_ENV_SIGNALS:
        matched = [k for k in keys if (src.get(k) or "").strip()]
        if matched:
            signals.extend(matched)
            if inner_host is None:
                inner_host = host_name

    orca_exe, orca_cli_source = _resolve_orca_exe_from_env(src)
    orca_cli_available = bool(which_fn(orca_exe))

    if orca_handle_present:
        detected_host = "orca"
    elif inner_host:
        detected_host = inner_host
    else:
        detected_host = "cli"

    orca_ready = orca_handle_present and orca_cli_available
    available_runtimes = ["local", "orca"] if orca_ready else ["local"]
    recommended_runtime = "orca" if orca_ready else "local"

    if orca_ready:
        note = (
            "Active Orca coordinator terminal detected; --runtime auto automatically activates "
            "execution_runtime='orca' (budget_policy='soft', max_concurrency=2, strong cross-vendor "
            "harness defaults) for maximum effectiveness and throughput. Pass --runtime local to override."
        )
    elif orca_handle_present:
        note = (
            "ORCA_TERMINAL_HANDLE is set, but the configured Orca CLI executable was not found on PATH; "
            "falling back to --runtime local."
        )
    elif detected_host == "agy":
        note = (
            "Antigravity host detected; using --runtime local "
            "(Kapi never enables automatic swarm without explicit mandate)."
        )
    else:
        note = (
            "Local runtime active. Run inside an Orca terminal to auto-activate Orca multi-harness "
            "orchestration, or explicitly pass --runtime orca."
        )

    return {
        "detected_host": detected_host,
        "inner_host": inner_host if orca_handle_present else None,
        "signals": signals,
        "orca_terminal_present": orca_handle_present,
        "orca_cli_source": orca_cli_source,
        "orca_cli_available": orca_cli_available,
        "available_runtimes": available_runtimes,
        "recommended_runtime": recommended_runtime,
        "automatic_runtime_switch": orca_ready,
        "automatic_swarm": False,
        "recommendation_note": note,
    }


def resolve_caller_host(
    caller: str | None,
    env: Mapping[str, str] | None = None,
    *,
    which_fn=shutil.which,
) -> str:
    """Resolve explicit `--host` (including `--host auto`) to a concrete HOSTS value.

    When omitted (None), auto-activates ``"orca"`` inside an active Orca terminal and
    defaults to ``"cli"`` otherwise (preserving legacy CLI/CI compatibility).
    """
    if caller is None:
        src = os.environ if env is None else env
        return "orca" if (src.get("ORCA_TERMINAL_HANDLE") or "").strip() else "cli"
    val = caller.strip().lower()
    if val == "auto":
        return detect_environment(env, which_fn=which_fn)["detected_host"]
    if val in HOSTS:
        return val
    raise ValueError(f"unsupported host: {caller!r}")


class HostStore(KapiStore):
    """Attach the caller to events and check the observed revision inside the writer lock."""

    def __init__(self, path, host, *, approval_id=None, revision=None, idempotency_key=None):
        self.host = host
        self.parent_revision = None
        self.approval_id = approval_id
        self.expected_revision = revision
        self.idempotency_key = (
            idempotency_key.strip()
            if isinstance(idempotency_key, str) and idempotency_key.strip()
            else None
        )
        super().__init__(path)

    def _append_event(self, conn, goal_id, kind, payload):
        super()._append_event(conn, goal_id, kind, {**payload, "host": self.host})

    @contextmanager
    def _tx(self):
        with super()._tx() as conn:
            if self.parent_revision:
                gid, revision = self.parent_revision
                if not conn.execute(
                    "SELECT 1 FROM goals WHERE goal_id=? AND revision=?",
                    (gid, revision),
                ).fetchone():
                    raise ConflictError("parent revision changed")
            if self.approval_id:
                row = conn.execute(
                    """SELECT g.revision, a.status, a.decision_idempotency_key, g.contract_json, g.execution_runtime
                    FROM goals g JOIN human_approvals a ON g.goal_id=a.goal_id WHERE a.approval_id=?""",
                    (self.approval_id,),
                ).fetchone()
                if not row:
                    raise NotFoundError("approval not found")
                if row["status"] != "pending":
                    # Allow matching idempotent replay to pass through to decide_approval()
                    if not (
                        self.idempotency_key is not None
                        and row["decision_idempotency_key"] == self.idempotency_key
                    ):
                        raise ConflictError(f"approval already decided ({row['status']})")
                else:
                    if self.expected_revision is None and (
                        row["contract_json"]
                        or self.host != "cli"
                        or (row["execution_runtime"] == "orca")
                    ):
                        raise ConflictError("approval requires --revision from goal show")
                    if (
                        self.expected_revision is not None
                        and self.expected_revision != row["revision"]
                    ):
                        raise ConflictError("stale approval revision")
            yield conn

    def viewed(self, goal_id, operation):
        if self.host != "cli":
            with self._tx() as conn:
                self._append_event(
                    conn, goal_id, "host.viewed", {"operation": operation}
                )


def resolve_defaults(args, root: Path, parent: dict | None):
    """Prefill supported goal options (including effectiveness-first Orca auto-activation), never IDs or approvals."""
    config = _legacy.project_dir(root) / "v3-router.toml"
    data = tomllib.loads(config.read_text()) if config.is_file() else {}
    project = {**data.get("goal", {}), **data.get("changes", {}).get(args.change, {})}
    inherited = {
        "generator": "generator_profile",
        "verifier": "verifier_profile",
        "planner": "planner_profile",
        "verifier_review": "verifier_review_mode",
        "max_no_progress": "max_no_progress_rounds",
        "total_budget_usd": "total_budget_usd",
        "daily_budget_usd": "daily_budget_usd",
        "max_rounds": "max_rounds",
        "execution_runtime": "execution_runtime",
        "max_concurrency": "max_concurrency",
    }
    defaults = {
        "generator": "deepseek",
        "verifier": "codex",
        "planner": None,
        "verifier_review": "off",
        "base_branch": "main",
        "metric_direction": "higher",
        "target_metric": None,
        "total_budget_usd": 50.0,
        "daily_budget_usd": 15.0,
        "max_rounds": 100,
        "max_no_progress": 5,
        "protected_path": [],
        "write_scope": [],
        "oracle_cmd": None,
        "holdout_dir": None,
        "execution_runtime": "local",
        "max_concurrency": 1,
        "title": args.change,
        "objective": f"Implement and verify {args.change}" if args.change else None,
    }
    if "runtime" in project and "execution_runtime" not in project:
        project["execution_runtime"] = project["runtime"]

    # Resolve execution_runtime first (effectiveness & throughput priority:
    # 'auto' activates 'orca' automatically inside a live Orca terminal with CLI available).
    raw_rt = getattr(args, "execution_runtime", None)
    if raw_rt is None:
        if parent and parent.get("execution_runtime"):
            raw_rt = parent["execution_runtime"]
        elif "execution_runtime" in project:
            raw_rt = project["execution_runtime"]
        else:
            raw_rt = "auto"
    if raw_rt == "auto":
        env_probe = detect_environment()
        raw_rt = "orca" if (env_probe["orca_terminal_present"] and env_probe["orca_cli_available"]) else "local"
    if raw_rt not in ("local", "orca"):
        raise ValueError("execution_runtime must be 'auto', 'local', or 'orca'")
    args.execution_runtime = raw_rt

    # Orca runtime prioritizes effectiveness & throughput: auto-default strong Orca-capable
    # generator, soft budget policy (unless caller explicitly forced 'hard'), and concurrency=2.
    if args.execution_runtime == "orca":
        ver_hint = (
            getattr(args, "verifier", None)
            or (parent.get("verifier_profile") if parent else None)
            or project.get("verifier")
            or "codex"
        )
        defaults["generator"] = "codex" if str(ver_hint).strip().lower() in ("claude", "claude-code", "cc") else "claude"
        defaults["max_concurrency"] = 2
        if getattr(args, "budget_policy", None) is None:
            args.budget_policy = "soft"
    elif getattr(args, "budget_policy", None) is None:
        args.budget_policy = "hard"

    for key, default in defaults.items():
        if key == "execution_runtime":
            continue
        if getattr(args, key, None) is None:
            value = project.get(key, default)
            if key == "target_metric" and getattr(args, "continue_from", None):
                # None is an explicit inherited condition, too.
                value = parent["contract"]["target_metric"]
            if parent and key in inherited:
                value = parent.get(inherited[key], value)
            setattr(args, key, value)
    for key in (
        "title",
        "objective",
        "oracle_cmd",
        "generator",
        "verifier",
        "base_branch",
    ):
        value = getattr(args, key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("missing or invalid --" + key.replace("_", "-"))
    if args.verifier_review not in ("off", "milestone", "always"):
        raise ValueError("invalid verifier_review")
    if any(
        not isinstance(getattr(args, k), list)
        or not all(isinstance(v, str) and v.strip() for v in getattr(args, k))
        for k in ("protected_path", "write_scope")
    ):
        raise ValueError("protected_path and write_scope must be arrays of paths")
    if any(
        type(v) not in (float, int) or not math.isfinite(v) or v <= 0
        for v in (args.total_budget_usd, args.daily_budget_usd)
    ):
        raise ValueError("positive finite budget caps required")
    if any(
        type(v) is not int or v < 1 for v in (args.max_rounds, args.max_no_progress)
    ):
        raise ValueError("positive round limits required")
    if args.execution_runtime not in ("local", "orca"):
        raise ValueError("execution_runtime must be 'local' or 'orca'")
    if type(args.max_concurrency) is not int or args.max_concurrency < 1:
        raise ValueError("max_concurrency must be an integer >= 1")
    if args.holdout_dir:
        args.holdout_dir = str((root / args.holdout_dir).resolve())
    return router.load_goal_profiles(root)


def binding(profile):
    """Public, non-credential fields, plus a hash covering all launch options."""
    return {
        "name": profile.name,
        "identity": router.canonical_profile_identity(profile),
        "fingerprint": router.profile_fingerprint(profile),
        "reservation_usd": router.estimate_max_reservation_usd(profile),
        "input_usd_per_1m": profile.input_usd_per_1m,
        "cached_input_usd_per_1m": profile.cached_input_usd_per_1m,
        "output_usd_per_1m": profile.output_usd_per_1m,
        "hard_budget": router.profile_allowed_for_budget_policy(profile, "hard"),
    }


def routing(
    generator,
    verifier,
    planner,
    review,
    budget_policy,
    profiles,
    *,
    execution_runtime: str = "local",
    coverage_mode: str = "strict_v2",
):
    gen, ver = router.assert_cross_vendor(generator, verifier, profiles)
    if router.infer_underlying_vendor(ver) == "xiaomi" or (
        (execution_runtime == "orca" or coverage_mode == "command_gate")
        and ver.tier == "cheap"
    ):
        raise router.CrossVendorViolationError(
            f"Verifier profile ({ver.name}) violates cost-tier invariant (cheap/mimo forbidden)"
        )
    if execution_runtime == "orca":
        if budget_policy not in ("soft", "observe"):
            raise ValueError(
                "Orca runtime cannot enforce hard provider limits. "
                "Explicitly authorize --budget-policy observe or --budget-policy soft."
            )
        from . import orca_client, orca_worker

        agent_id = orca_client.resolve_orca_agent_id(gen.name, cli_bin=gen.cli_bin)
        orca_worker.assert_fixed_agent_vendor_consistency(agent_id, gen, ver)
    if not router.profile_allowed_for_budget_policy(gen, budget_policy):
        raise ValueError(
            f"{gen.name} cannot enforce {budget_policy} limits. "
            "Use a compatible worker or explicitly authorize --budget-policy soft"
        )
    readonly_reviewer = False
    if review != "off":
        if coverage_mode == "command_gate" or budget_policy in ("soft", "observe"):
            from . import readonly_review as _ro_review

            if _ro_review.supports_readonly_review(ver):
                if not router.profile_allowed_for_budget_policy(ver, budget_policy):
                    raise ValueError(
                        f"verifier profile {ver.name!r} cannot enforce {budget_policy} limits"
                    )
                readonly_reviewer = True
        if not readonly_reviewer and not router.supports_tool_free(ver):
            raise ValueError(
                f"verifier profile {ver.name!r} cannot run tool-free evidence review"
            )
    selected = {"worker": (gen, "handoff" if gen.adapter == "handoff" else "worker")}
    if review != "off":
        selected["reviewer"] = (ver, "worker" if readonly_reviewer else "reviewer")
    if planner:
        selected["planner"] = (router.resolve_profile(planner, profiles), "planner")
    readiness = {}
    for name, (profile, role) in selected.items():
        issue = router.profile_issue(profile, role)
        if issue:
            raise ValueError(f"{name}: {issue}")
        readiness[name] = router.check_profile_readiness(
            profile, role=role, budget_policy=budget_policy
        )
    return {key: binding(p) for key, (p, _) in selected.items()}, readiness


def validate_task_profile(goal: dict, generator: str, profiles: dict) -> dict:
    """Validate an optional per-task generator profile override against goal invariants."""
    if goal.get("execution_runtime", "local") != "orca":
        raise ValueError("per-task --generator override is currently supported only on --runtime orca goals")
    gen, ver = router.assert_cross_vendor(generator, goal["verifier_profile"], profiles)
    if goal.get("budget_policy") not in ("soft", "observe"):
        raise ValueError("Orca runtime requires --budget-policy observe or --budget-policy soft")
    if ver.tier == "cheap" or router.infer_underlying_vendor(ver) == "xiaomi":
        raise router.CrossVendorViolationError(
            f"Verifier profile ({ver.name}) violates cost-tier invariant"
        )
    issue = router.profile_issue(gen, "handoff" if gen.adapter == "handoff" else "worker")
    if issue:
        raise ValueError(f"task generator: {issue}")
    from . import orca_client, orca_worker

    agent_id = orca_client.resolve_orca_agent_id(gen.name, cli_bin=gen.cli_bin)
    orca_worker.assert_fixed_agent_vendor_consistency(agent_id, gen, ver)
    if not router.profile_allowed_for_budget_policy(gen, goal["budget_policy"]):
        raise ValueError(
            f"task generator {gen.name!r} is incompatible with budget_policy={goal['budget_policy']!r}"
        )
    return binding(gen)


def set_worker(store, *, goal_id, revision, generator, preview, expect_digest):
    """Preflight outside the write lock. Compare revision, reservations and attempts in the same transaction."""
    goal = store.get_goal(goal_id)
    if goal["revision"] != revision:
        raise ConflictError("stale worker change revision")
    profiles = router.load_goal_profiles(goal["repo_root"])
    roles, readiness = routing(
        generator,
        goal["verifier_profile"],
        goal["planner_profile"],
        goal["verifier_review_mode"],
        goal["budget_policy"],
        profiles,
        execution_runtime=goal.get("execution_runtime", "local"),
        coverage_mode=(goal.get("contract") or {}).get("coverage_mode", "strict_v2"),
    )
    worker = roles["worker"]
    if readiness["worker"]["adapter"] == "handoff" and not goal["contract"]:
        raise ValueError("ZCode requires an OpenSpec goal")
    before = ((goal.get("contract") or {}).get("policy", {}).get("roles") or {}).get(
        "worker", {}
    )
    if before.get("fingerprint") != goal["profile_hash"]:
        before = next(
            (
                e["payload"]["after"]
                for e in store.list_events(goal_id, limit=-1)
                if e["kind"] == "goal.worker_changed"
            ),
            {},
        )
    change = {
        "goal_id": goal_id,
        "revision": revision,
        "budget_policy": goal["budget_policy"],
        "before": {
            **before,
            "name": goal["generator_profile"],
            "fingerprint": goal["profile_hash"],
        },
        "after": worker,
        "roles": roles,
    }
    token = contracts.digest(change)
    if preview:
        return {"preview": change, "digest": token, "readiness": readiness}
    if token != expect_digest:
        raise ConflictError("confirm the latest --preview using --expect-digest")
    for role, status in readiness.items():
        if not status["ready"]:
            raise ConflictError(f"{role}: {status['detail']}")
    with store._tx() as conn:
        current = conn.execute(
            "SELECT * FROM goals WHERE goal_id=?", (goal_id,)
        ).fetchone()
        if not current or current["revision"] != revision:
            raise ConflictError("goal closed, blocked or revision changed")
        pending_aprs = conn.execute(
            "SELECT approval_id, kind FROM human_approvals WHERE goal_id=? AND status='pending'",
            (goal_id,),
        ).fetchall()
        pending_kinds = {str(r["kind"]) for r in pending_aprs}
        recovering_worker_block = (
            current["phase"] == "needs_human"
            and str(current["blocked_code"] or "").startswith("worker_")
            and (not pending_kinds or pending_kinds == {"switch_worker"})
        )
        if current["phase"] not in ("paused", "active") and not recovering_worker_block:
            raise ConflictError("goal closed, blocked or revision changed")
        if current["wait_kind"] or (pending_aprs and not recovering_worker_block):
            raise ConflictError("goal has pending authorization or budget wait")
        if conn.execute(
            """SELECT 1 FROM attempts WHERE goal_id=? AND
                 (status IN ('reserved','running','committed','verifying') OR promote_old_sha IS NOT NULL)""",
            (goal_id,),
        ).fetchone() or store._has_open_auxiliary_reservation_in_conn(conn, goal_id):
            raise ConflictError("worker has pending work or unsettled charges")
        snap = store._budget_snapshot_in_conn(conn, goal_id)
        if (
            snap.total_reserved_usd > 0
            or worker["reservation_usd"] > snap.dispatchable_usd
        ):
            raise ConflictError("budget does not cover replacement worker")
        now_ts = time.time()
        if recovering_worker_block:
            conn.execute(
                """UPDATE goals
                   SET generator_profile=?, profile_hash=?, phase='paused',
                       blocked_code=NULL, blocked_message=NULL,
                       revision=revision+1, updated_at=?
                   WHERE goal_id=?""",
                (worker["name"], worker["fingerprint"], now_ts, goal_id),
            )
            if pending_aprs:
                conn.execute(
                    """UPDATE human_approvals
                       SET status='approved', decision_note=?, decided_at=?
                       WHERE goal_id=? AND kind='switch_worker' AND status='pending'""",
                    (f"switched worker to {worker['name']}", now_ts, goal_id),
                )
        else:
            conn.execute(
                """UPDATE goals SET generator_profile=?, profile_hash=?, revision=revision+1,
                         updated_at=? WHERE goal_id=?""",
                (worker["name"], worker["fingerprint"], now_ts, goal_id),
            )
        store._append_event(conn, goal_id, "goal.worker_changed", change)
    return {"goal": store.get_goal(goal_id)}


def continuation_request(args) -> str:
    """Pin explicit options so retries work even after the checkout has changed."""
    fields = (
        "change",
        "continue_from",
        "title",
        "objective",
        "oracle_cmd",
        "base_branch",
        "protected_path",
        "write_scope",
        "metric_direction",
        "target_metric",
        "total_budget_usd",
        "daily_budget_usd",
        "max_no_progress",
        "max_rounds",
        "generator",
        "verifier",
        "planner",
        "holdout_dir",
        "verifier_review",
        "budget_policy",
    )
    payload = {field: getattr(args, field) for field in fields}
    rt = getattr(args, "execution_runtime", None) or "local"
    mc = int(getattr(args, "max_concurrency", None) or 1)
    if rt != "local" or mc != 1:
        payload["execution_runtime"] = rt
        payload["max_concurrency"] = mc
    return contracts.digest(payload)


def require_replacement_consent(args, contract: dict) -> None:
    if (
        contract.get("series", {}).get("requires_acceptance")
        and not args.accept_replacements
    ):
        raise ConflictError(
            "review the changed obligations and confirm with --accept-replacements"
        )


def confirmed_continuation(store, root, args, request):
    """Do not depend on today's files or today's parent phase for a replay."""
    from .store import request_goal_id

    if args.preview:
        return None
    try:
        goal = store.get_goal(request_goal_id(root, args.request_id))
    except NotFoundError:
        return None
    frozen = goal["contract"] or {}
    contracts.validate_contract(frozen)
    if (
        goal["repo_root"] != str(root)
        or not frozen.get("series")
        or frozen["contract_digest"] != args.expect_digest
        or frozen["policy"].get("continuation_request") != request
    ):
        raise ConflictError("request id reused with different authorization")
    require_replacement_consent(args, frozen)
    return goal


def inherit_continuation(root, args, parent):
    if parent["repo_root"] != str(root):
        raise ConflictError("continuation requires the same repository")
    frozen = parent["contract"]
    contracts.validate_contract(frozen)
    # Determine if this continuation is transitioning to Orca runtime (which requires soft budget policy).
    req_rt = getattr(args, "execution_runtime", None)
    if req_rt == "auto":
        env_probe = detect_environment()
        eff_rt = "orca" if (env_probe["orca_terminal_present"] and env_probe["orca_cli_available"]) else (parent.get("execution_runtime") or "local")
    elif req_rt in ("local", "orca"):
        eff_rt = req_rt
    else:
        eff_rt = parent.get("execution_runtime") or "local"

    # Pin before loading per-change defaults or running the describe command.
    target_budget_policy = parent["budget_policy"]
    if eff_rt == "orca" and parent["budget_policy"] == "hard" and getattr(args, "budget_policy", None) != "hard":
        target_budget_policy = "soft"
    pinned = {
        "base_branch": parent["working_sha"],
        "protected_path": frozen["protected_paths"],
        "oracle_cmd": frozen["oracle_cmd"],
        "metric_direction": frozen["metric_direction"],
        "target_metric": frozen["target_metric"],
        "verifier_review": frozen["verifier_review_mode"],
        "holdout_dir": parent["holdout_dir"] or "",
        "total_budget_usd": parent["total_budget_usd"],
        "daily_budget_usd": parent["daily_budget_usd"],
        "budget_policy": target_budget_policy,
    }
    if args.holdout_dir:
        args.holdout_dir = str((root / args.holdout_dir).resolve())
    for key, value in pinned.items():
        supplied = getattr(args, key)
        if supplied is not None and supplied != value:
            raise ConflictError(f"continuation cannot change --{key.replace('_', '-')}")
        setattr(args, key, value)
    for key in ("title", "objective"):
        if getattr(args, key) is None:
            setattr(args, key, parent[key])
    if args.write_scope is None:
        args.write_scope = frozen["write_scopes"]
    args.parent_goal = args.continue_from
