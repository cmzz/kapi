"""CLI subcommands for Kapi persistent goals (wired into ``kapi.cli``)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from kapi import __version__
from .. import _io
from . import challenge, contracts, external, host
from . import daemon as _daemon
from . import digest as _digest
from . import oracle as _oracle
from . import registry as _registry
from . import router as _router
from .store import ConflictError, NotFoundError, KapiStore, default_db_path


def _resolve_repo_root(explicit_repo: str | None = None) -> Path:
    base = Path(explicit_repo).resolve() if explicit_repo else Path.cwd().resolve()
    proc = subprocess.run(["git", "-C", str(base), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return base


def _resolve_db_path(args: argparse.Namespace, repo_root: Path | None = None) -> Path:
    db = getattr(args, "db", None) or os.environ.get("KAPI_DB_PATH")
    if db:
        return Path(db)
    root = repo_root if repo_root is not None else _resolve_repo_root(getattr(args, "repo", None))
    return default_db_path(root)


def _resolved_caller(args: argparse.Namespace) -> str:
    return host.resolve_caller_host(getattr(args, "caller", "cli"))


def _store_from_args(args: argparse.Namespace) -> KapiStore:
    path = _resolve_db_path(args)
    if hasattr(args, "caller"):
        return host.HostStore(path, _resolved_caller(args), approval_id=getattr(args, "approval_id", None),
                              revision=getattr(args, "revision", None))
    return KapiStore(path)


def _registry_from_args(args: argparse.Namespace) -> _registry.ToolRegistry:
    root = getattr(args, "registry_dir", None)
    return _registry.ToolRegistry(Path(root) if root else _registry.default_registry_dir())


def register_v3_parsers(sub: argparse._SubParsersAction) -> None:
    """Attach Kapi command groups to the root ``kapi`` parser."""

    from . import collaboration
    collaboration.register(sub)

    # ===== goal =====
    p_goal = sub.add_parser("goal", help="Durable goals and Orca multi-harness orchestration")
    p_goal.add_argument("--db", default=None, help="Override SQLite goal store path")
    sub_goal = p_goal.add_subparsers(dest="goal_cmd", required=True)

    p_gc = sub_goal.add_parser("create", help="Preview or confirm a new durable goal")
    p_gc.add_argument("--repo", default=".")
    p_gc.add_argument("--change", help="Bind to a single OpenSpec change ID")
    p_gc.add_argument("--request-id", help="Idempotency key reused across retries and hosts")
    p_gc.add_argument("--parent-goal", help="Link to a separate goal without inheriting delivery or ledger")
    confirm = p_gc.add_mutually_exclusive_group()
    confirm.add_argument("--preview", action="store_true")
    confirm.add_argument("--expect-digest")
    p_gc.add_argument("--title")
    p_gc.add_argument("--objective")
    p_gc.add_argument("--verifier-cmd", "--oracle-cmd", dest="oracle_cmd", help="Independent verification oracle command")
    p_gc.add_argument("--base-branch")
    p_gc.add_argument("--protected-path", action="append")
    p_gc.add_argument("--write-scope", action="append")
    p_gc.add_argument("--metric-direction", choices=["higher", "lower"])
    p_gc.add_argument("--target-metric", type=float)
    p_gc.add_argument("--total-budget-usd", type=float)
    p_gc.add_argument("--daily-budget-usd", type=float)
    p_gc.add_argument("--max-no-progress", type=int)
    p_gc.add_argument("--max-rounds", type=int)
    p_gc.add_argument("--generator", "--worker", dest="generator")
    p_gc.add_argument("--verifier")
    p_gc.add_argument("--planner")
    p_gc.add_argument("--holdout-dir", help="Hold-out verification directory outside the repository")
    p_gc.add_argument("--verifier-review", choices=["off", "milestone", "always"])
    p_gc.add_argument("--budget-policy", choices=["observe", "soft", "hard"],
                      help="observe tracks spend without blocking (best for coding plans); soft settles post-run; hard enforces pre-dispatch cap")
    p_gc.add_argument("--runtime", dest="execution_runtime", choices=["auto", "local", "orca"], default=None,
                      help="Execution runtime: auto (default; auto-activates orca inside active Orca terminals), local, or orca")
    p_gc.add_argument("--max-concurrency", type=int, default=None,
                      help="Max parallel code tasks with disjoint write_scopes (default: 1 local, 2 orca)")
    p_gc.set_defaults(handler=cmd_goal_create, _cmd_path="goal create")

    p_gfs = sub_goal.add_parser("from-spec", help="Single-command OpenSpec-to-Goal launcher (auto-imports tasks.md DAG & .kapi/verify.toml)")
    p_gfs.add_argument("--repo", default=".")
    p_gfs.add_argument("--change", required=True, help="OpenSpec change ID under openspec/changes/<change>")
    p_gfs.add_argument("--base-branch", default=None)
    p_gfs.add_argument("--verify-config", default=None, help="Repo-relative path to `.kapi/verify.toml`")
    p_gfs.add_argument("--test-cmd", default=None, help="Fallback verification command (honest command_gate)")
    p_gfs.add_argument("--protected-path", action="append", default=[])
    p_gfs.add_argument("--requires-bin", action="append", default=[])
    p_gfs.add_argument("--write-scope", action="append", default=[])
    p_gfs.add_argument("--generator", "--worker", dest="generator", default=None)
    p_gfs.add_argument("--verifier", default=None)
    p_gfs.add_argument("--verifier-review", choices=["off", "final", "progressive", "milestone", "always"], default="final")
    p_gfs.add_argument("--budget-policy", choices=["observe", "soft", "hard"], default="observe")
    p_gfs.add_argument("--total-budget-usd", type=float, default=200.0)
    p_gfs.add_argument("--daily-budget-usd", type=float, default=100.0)
    p_gfs.add_argument("--max-rounds", type=int, default=100)
    p_gfs.add_argument("--max-no-progress", type=int, default=8)
    p_gfs.add_argument("--runtime", dest="execution_runtime", choices=["auto", "local", "orca"], default="auto")
    p_gfs.add_argument("--max-concurrency", type=int, default=None)
    p_gfs.add_argument("--request-id", default=None)
    p_gfs.add_argument("--skip-preflight", action="store_true")
    p_gfs.add_argument(
        "--no-section-barriers",
        action="store_true",
        help="Do not add implicit sequential wave barriers between markdown sections in tasks.md (only honor explicit depends_on)",
    )
    p_gfs.add_argument(
        "--batch-by-section",
        action="store_true",
        help="Contract tightly coupled checkboxes within each section into 1 macro hot-session task (3-4x faster)",
    )
    p_gfs.add_argument(
        "--auto-deps",
        action="store_true",
        help="Auto-enable zero-trust CoW dependency caching for unambiguous JS/TS lockfiles (--ignore-scripts)",
    )
    p_gfs.add_argument(
        "--allow-kapi-source-edits",
        action="store_true",
        help="Explicitly authorize editing src/kapi/** (requires externally installed kapi binary outside target repo)",
    )
    p_gfs.add_argument("--node", default=None, help="Submit Goal to a registered remote node name or ad-hoc spec (orca:<env>, ssh:<host>, http(s)://...)")
    p_gfs.add_argument(
        "--remote-runtime",
        choices=["local", "orca"],
        default=None,
        help="Execution runtime on the remote node (defaults to node config or 'local')",
    )
    p_gfs.add_argument("--remote-repo", default=None, help="Override repository directory path on the remote node")
    p_gfs.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_gfs.add_argument("--receipts-file", default=None, help="Override ~/.kapi/remote-receipts.json path")
    p_gfs.add_argument("--submission-id", default=None, help="Explicit idempotency submission_id for remote replay safety")
    p_gfs.add_argument(
        "--sync-base",
        action="store_true",
        help="Fetch origin and fast-forward local base branch (--ff-only) before compiling contract",
    )
    p_gfs.add_argument("--yes", action="store_true", help="Confirm preview and atomically create + import DAG + start goal")
    p_gfs.add_argument("--run", action="store_true", help="Also run one daemon tick immediately after launch (implies --yes)")
    p_gfs.set_defaults(handler=cmd_goal_from_spec, _cmd_path="goal from-spec")

    p_gl = sub_goal.add_parser("list", help="List durable goals")
    p_gl.add_argument("--phase", default=None)
    p_gl.set_defaults(handler=cmd_goal_list, _cmd_path="goal list")

    p_gs = sub_goal.add_parser("show", aliases=["status"], help="Inspect goal details and budget snapshot (alias: status)")
    p_gs.add_argument("--goal-id", required=True)
    p_gs.add_argument("--brief", action="store_true", help="Compact 1-line JSON summary (phase, tasks, unread advisories, next action)")
    p_gs.add_argument("--node", default=None, help="Query authoritative status from a remote node")
    p_gs.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_gs.add_argument("--db", default=argparse.SUPPRESS, help="Override SQLite goal store path")
    p_gs.set_defaults(handler=cmd_goal_show, _cmd_path="goal show")

    p_gfetch = sub_goal.add_parser("fetch", help="Fetch and SHA-verify a remote Goal's result commit into local Git")
    p_gfetch.add_argument("--goal-id", required=True)
    p_gfetch.add_argument("--node", required=True, help="Registered remote node name or ad-hoc spec")
    p_gfetch.add_argument("--repo", default=".")
    p_gfetch.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_gfetch.set_defaults(handler=cmd_goal_fetch, _cmd_path="goal fetch")

    p_grl = sub_goal.add_parser("remote-list", help="List read-only local receipts for remotely submitted Goals")
    p_grl.add_argument("--receipts-file", default=None, help="Override ~/.kapi/remote-receipts.json path")
    p_grl.set_defaults(handler=cmd_goal_remote_list, _cmd_path="goal remote-list")

    p_ch = sub_goal.add_parser("challenge", help="Re-verify a delivered version and candidate against hold-out cases")
    p_ch.add_argument("--goal-id", required=True, help="Verified goal version to challenge")
    p_ch.add_argument("--candidate", required=True, help="Candidate commit or Git ref")
    p_ch.add_argument("--suite", required=True, help="Trusted external challenge directory (judge.py + openspec/)")
    p_ch.add_argument("--change", required=True, help="OpenSpec change name for the challenge suite")
    p_ch.add_argument("--include-path", action="append", default=[], help="Extra diff path to include in this challenge (repeatable)")
    p_ch.add_argument("--repeat", type=int, default=1, metavar="N", help="Run 1..5 repeated rounds on each side (default: 1)")
    confirm = p_ch.add_mutually_exclusive_group(required=True)
    confirm.add_argument("--preview", action="store_true", help="Preview challenge inputs without executing")
    confirm.add_argument("--expect-digest", help="Confirm input digest and execute hold-out challenge")
    p_ch.set_defaults(handler=cmd_goal_challenge, _cmd_path="goal challenge")

    p_gt = sub_goal.add_parser("add-task", help="Append a task to a goal's ready queue")
    p_gt.add_argument("--goal-id", required=True)
    p_gt.add_argument("--subject", required=True)
    p_gt.add_argument("--description", required=True)
    p_gt.add_argument("--kind", default="code")
    p_gt.add_argument("--depends-on", action="append", default=[])
    p_gt.add_argument("--priority", type=int, default=100)
    p_gt.add_argument("--task-key")
    p_gt.add_argument("--scenario", action="append")
    p_gt.add_argument("--optional", action="store_true")
    p_gt.add_argument("--write-scope", action="append")
    p_gt.add_argument("--generator", "--worker", dest="generator", default=None,
                      help="Optional per-task executor profile (enforces cross-vendor & cost-tier checks)")
    p_gt.set_defaults(handler=cmd_goal_add_task, _cmd_path="goal add-task")

    p_gat = sub_goal.add_parser("amend-task", help="Clarify a task description (and optionally reset a failed task) while goal is paused/needs_human")
    p_gat.add_argument("--goal-id", required=True)
    p_gat.add_argument("--task-id", required=True)
    p_gat.add_argument("--revision", type=int, required=True, help="Current revision from goal show")
    amend_text = p_gat.add_mutually_exclusive_group()
    amend_text.add_argument("--append-note", default=None, help="Clarification note appended to task description")
    amend_text.add_argument("--description", default=None, help="Full replacement task description")
    p_gat.add_argument("--retry", dest="retry_failed", action="store_true", help="Reset a failed task back to pending with retry_count=0")
    p_gat.set_defaults(handler=cmd_goal_amend_task, _cmd_path="goal amend-task")

    p_start = sub_goal.add_parser("start", help="Atomically confirm and start the initial task plan")
    p_start.add_argument("--goal-id", required=True)
    p_start.add_argument("--plan-digest", required=True)
    p_start.add_argument("--start-key", required=True)
    p_start.set_defaults(handler=cmd_goal_start, _cmd_path="goal start")

    p_worker = sub_goal.add_parser("set-worker", help="Preview and confirm switching a goal's executor profile")
    p_worker.add_argument("--goal-id", required=True)
    p_worker.add_argument("--revision", type=int, required=True)
    p_worker.add_argument("--generator", "--worker", dest="generator", required=True)
    auth = p_worker.add_mutually_exclusive_group(required=True)
    auth.add_argument("--preview", action="store_true")
    auth.add_argument("--expect-digest")
    p_worker.set_defaults(handler=cmd_goal_set_worker, _cmd_path="goal set-worker")

    p_gp = sub_goal.add_parser("pause", help="Pause an active goal")
    p_gp.add_argument("--goal-id", required=True)
    p_gp.add_argument("--reason", default="manual_pause")
    p_gp.set_defaults(handler=cmd_goal_pause, _cmd_path="goal pause")

    p_gr = sub_goal.add_parser("resume", help="Resume a paused goal")
    p_gr.add_argument("--goal-id", required=True)
    p_gr.add_argument("--add-rounds", type=int, default=0, help="Add extra rounds when resuming")
    p_gr.add_argument("--add-budget-usd", type=float, default=0.0, help="Increase total USD budget cap when resuming")
    p_gr.add_argument("--add-daily-budget-usd", type=float, default=0.0, help="Increase daily USD budget cap when resuming")
    p_gr.add_argument("--budget-policy", choices=["observe", "soft", "hard"], default=None,
                      help="Optionally switch budget policy when resuming (e.g. --budget-policy observe to unblock paused_budget)")
    p_gr.add_argument("--retry-failed", action="store_true", help="Reset failed tasks back to pending on resume")
    p_gr.set_defaults(handler=cmd_goal_resume, _cmd_path="goal resume")

    p_ga = sub_goal.add_parser("approve", help="Approve or reject a pending human decision gate")
    p_ga.add_argument("--approval-id", required=True)
    p_ga.add_argument("--decision", choices=["approved", "rejected"], default="approved")
    p_ga.add_argument("--note", default="")
    p_ga.add_argument("--resume-goal", action="store_true")
    p_ga.add_argument("--add-budget-usd", type=float, default=0.0)
    p_ga.add_argument("--add-daily-budget-usd", type=float, default=0.0)
    p_ga.add_argument("--add-rounds", type=int, default=0, help="Add extra rounds on approval")
    p_ga.add_argument("--retry-failed", action="store_true", help="Reset failed tasks to pending when resuming")
    p_ga.add_argument("--switch-generator", default=None, help="Atomically switch goal generator_profile on approval (enforces cross-vendor orthogonality)")
    p_ga.set_defaults(handler=cmd_goal_approve, _cmd_path="goal approve")

    p_gd = sub_goal.add_parser("digest", help="Output structured Executive Digest (JSON or Markdown)")
    p_gd.add_argument("--goal-id", required=True)
    p_gd.add_argument("--format", choices=["json", "markdown"], default="json")
    p_gd.add_argument("--since", default=None, help="Incremental cursor (`<event_id>:<revision>`) returning delta + prefix_hash + refs")
    p_gd.set_defaults(handler=cmd_goal_digest, _cmd_path="goal digest")

    p_gadv = sub_goal.add_parser("advise", help="Non-hijacking Layer-5 goal-drift advisories (info/warning/critical)")
    sub_gadv = p_gadv.add_subparsers(dest="advise_cmd", required=True)
    p_ga_add = sub_gadv.add_parser("add", help="Record an evidence-backed non-blocking advisory")
    p_ga_add.add_argument("--goal-id", required=True)
    p_ga_add.add_argument("--severity", choices=["info", "warning", "critical"], default="info")
    p_ga_add.add_argument("--message", required=True)
    p_ga_add.add_argument("--evidence-ref", default="", help="Required for warning/critical (e.g. file:line, URL, or check id)")
    p_ga_add.add_argument("--source", default="advisor")
    p_ga_add.set_defaults(handler=cmd_goal_advise_add, _cmd_path="goal advise add")
    p_ga_ls = sub_gadv.add_parser("list", help="List advisories for a goal")
    p_ga_ls.add_argument("--goal-id", required=True)
    p_ga_ls.add_argument("--all", dest="include_all", action="store_true")
    p_ga_ls.set_defaults(handler=cmd_goal_advise_list, _cmd_path="goal advise list")
    p_ga_ack = sub_gadv.add_parser("ack", help="Acknowledge or dismiss an open advisory")
    p_ga_ack.add_argument("--goal-id", required=True)
    p_ga_ack.add_argument("--advisory-id", required=True)
    p_ga_ack.add_argument("--disposition", choices=["acknowledged", "dismissed"], default="acknowledged")
    p_ga_ack.add_argument("--note", default="")
    p_ga_ack.set_defaults(handler=cmd_goal_advise_ack, _cmd_path="goal advise ack")

    p_gcst = sub_goal.add_parser("constrain", help="Manage <=500-token Working-State Constraints Ledger for a goal")
    sub_gcst = p_gcst.add_subparsers(dest="constrain_cmd", required=True)
    p_gc_add = sub_gcst.add_parser("add", help="Add an active working-state constraint (tail-injected for KV cache)")
    p_gc_add.add_argument("--goal-id", required=True)
    p_gc_add.add_argument("--body", required=True)
    p_gc_add.add_argument("--invalidate-if", dest="invalidation_condition", default="")
    p_gc_add.add_argument("--supersedes", dest="supersedes_id", default="")
    p_gc_add.set_defaults(handler=cmd_goal_constrain_add, _cmd_path="goal constrain add")
    p_gc_cls = sub_gcst.add_parser("close", help="Close an active working-state constraint")
    p_gc_cls.add_argument("--goal-id", required=True)
    p_gc_cls.add_argument("--constraint-id", required=True)
    p_gc_cls.add_argument("--reason", default="resolved")
    p_gc_cls.set_defaults(handler=cmd_goal_constrain_close, _cmd_path="goal constrain close")
    p_gc_lst = sub_gcst.add_parser("list", help="List working-state constraints and rendered tail budget")
    p_gc_lst.add_argument("--goal-id", required=True)
    p_gc_lst.add_argument("--all", dest="include_all", action="store_true")
    p_gc_lst.set_defaults(handler=cmd_goal_constrain_list, _cmd_path="goal constrain list")

    p_gweb = sub_goal.add_parser("dashboard", help="Launch local Mission Control web dashboard")
    p_gweb.add_argument("--host", default="127.0.0.1")
    p_gweb.add_argument("--port", type=int, default=8765)
    p_gweb.set_defaults(handler=cmd_goal_dashboard, _cmd_path="goal dashboard")

    p_env = sub_goal.add_parser("env", help="Probe host and available runtimes (read-only)")
    p_env.set_defaults(handler=cmd_goal_env, _cmd_path="goal env")

    p_attach = sub_goal.add_parser("attach", help="Bind or take over an existing goal from the active Orca session")
    p_attach.add_argument("--goal-id", required=True)
    p_attach.add_argument("--orca-handle", default=None, help="Orca coordinator handle (defaults to ORCA_TERMINAL_HANDLE)")
    p_attach.add_argument("--run-id", default=None, help="Optional existing Orca Run ID")
    p_attach.add_argument("--no-resume", action="store_true", help="Rebind run without automatically resuming awaiting_coordinator")
    p_attach.set_defaults(handler=cmd_goal_attach, _cmd_path="goal attach")

    p_orca = sub_goal.add_parser("orca", help="Inspect Orca runtime state, sync decision gates, and exchange structured messages")
    sub_orca = p_orca.add_subparsers(dest="orca_cmd", required=True)
    p_os = sub_orca.add_parser("status", help="Show Orca Run and external dispatch bindings for a goal")
    p_os.add_argument("--goal-id", required=True)
    p_os.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca status")

    p_og = sub_orca.add_parser("sync-gates", help="Mirror pending Kapi approvals to Orca Decision Gates")
    p_og.add_argument("--goal-id", required=True)
    p_og.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca sync-gates")

    p_obs = sub_orca.add_parser("bot-setup", help="Emit staged Orca Bot Layer-5 Advisor setup commands wired to `kapi mcp --advisor`")
    p_obs.add_argument("--name", default="kapi-advisor", help="Proposed Orca Bot name (default: kapi-advisor)")
    p_obs.add_argument("--agent", default="codex", help="Advisor agent engine (default: codex)")
    p_obs.add_argument("--db", default=None, help="Optional SQLite DB path to lock the advisor MCP server to")
    p_obs.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca bot-setup")

    p_oa = sub_orca.add_parser("abandon", help="Explicitly fence an Orca dispatch without claiming process exit")
    p_oa.add_argument("--goal-id", required=True)
    p_oa.add_argument("--attempt-id", required=True)
    p_oa.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca abandon")

    p_od = sub_orca.add_parser("deny", help="Soft-deny a worker permission prompt with a reason while keeping worker context alive")
    p_od.add_argument("--goal-id", required=True)
    p_od.add_argument("--attempt-id", required=True)
    p_od.add_argument("--prompt-id", required=True, help="Orca approval/prompt id from the worker escalation")
    p_od.add_argument("--reason", required=True, help="Reasoned steering message (never expands contract/budget/write_scopes)")
    p_od.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca deny")

    p_om = sub_orca.add_parser("send", help="Send structured contract/commit/evidence metadata to an Orca worker or run")
    p_om.add_argument("--goal-id", required=True)
    p_om.add_argument("--to", required=True)
    p_om.add_argument("--subject", required=True)
    p_om.add_argument("--type", dest="msg_type", default="status")
    p_om.add_argument("--contract-ref", default=None)
    p_om.add_argument("--commit-sha", default=None)
    p_om.add_argument("--evidence-path", default=None)
    p_om.add_argument("--blocker", default=None)
    p_om.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca send")

    p_op = sub_orca.add_parser("poll", help="Read structured messages from the goal's Orca Run inbox")
    p_op.add_argument("--goal-id", required=True)
    p_op.add_argument("--consume", action="store_true", help="Consume messages (default: non-destructive --peek)")
    p_op.add_argument("--types", default=None, help="Comma-separated message type filter")
    p_op.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca poll")

    p_or = sub_orca.add_parser("reply", help="Reply to an Orca message with structured contract/commit/evidence metadata")
    p_or.add_argument("--goal-id", required=True)
    p_or.add_argument("--message-id", required=True)
    p_or.add_argument("--contract-ref", default=None)
    p_or.add_argument("--commit-sha", default=None)
    p_or.add_argument("--evidence-path", default=None)
    p_or.add_argument("--blocker", default=None)
    p_or.set_defaults(handler=cmd_goal_orca, _cmd_path="goal orca reply")

    for cmd in (p_gc, p_gfs, p_gl, p_gs, p_gfetch, p_grl, p_gt, p_gat, p_start, p_worker, p_gp, p_gr, p_ga, p_gd, p_ch, p_attach, p_os, p_og, p_oa, p_od, p_om, p_op, p_or):
        cmd.add_argument("--host", dest="caller", choices=host.HOST_CHOICES, default=None)
    for cmd in (p_gp, p_gr, p_ga):
        cmd.add_argument("--revision", type=int, help="Current revision from goal show")
    external.register(sub_goal)
    sub_goal.choices["handoff"].add_argument("--host", dest="caller", choices=host.HOST_CHOICES, default=None)

    # ===== daemon =====
    p_daemon = sub.add_parser("daemon", help="Crash-resilient single-writer goal scheduler daemon")
    p_daemon.add_argument("--db", default=None)
    sub_daemon = p_daemon.add_subparsers(dest="daemon_cmd", required=True)

    p_dr = sub_daemon.add_parser("run", help="Run the daemon scheduler loop (--once / --max-ticks supported)")
    p_dr.add_argument("--goal-id", default=None)
    p_dr.add_argument("--once", action="store_true")
    p_dr.add_argument("--max-ticks", type=int, default=None)
    p_dr.add_argument("--poll-sec", type=float, default=5.0)
    p_dr.add_argument(
        "--exit-on-block",
        action="store_true",
        help="In single-goal mode (--goal-id), exit immediately with code 3 when blocked without wake_at (default on for unbounded --goal-id runs)",
    )
    p_dr.add_argument(
        "--keep-waiting",
        action="store_true",
        help="In single-goal mode (--goal-id), keep polling while blocked (needs_human/paused) instead of exiting with code 3",
    )
    p_dr.add_argument("--quiet", action="store_true", help="Suppress live stderr progress lines")
    p_dr.add_argument("--no-lock", action="store_true", help="Disable single-instance daemon flock")
    p_dr.add_argument("--sync", action="store_true", help="Use legacy synchronous single-threaded scheduler loop instead of async parallel scheduler")
    p_dr.add_argument("--max-goal-workers", type=int, default=4, help="Max concurrent goal/task workers in async scheduler mode (default: 4)")
    p_dr.set_defaults(handler=cmd_daemon_run, _cmd_path="daemon run")

    p_drec = sub_daemon.add_parser("reconcile", help="Manually trigger 3-fault-point crash recovery reconciliation")
    p_drec.add_argument("--goal-id", required=True)
    p_drec.set_defaults(handler=cmd_daemon_reconcile, _cmd_path="daemon reconcile")

    # ===== oracle / verifier =====
    p_oracle = sub.add_parser("oracle", aliases=["verifier"], help="Independent anti-tampering verification oracle (alias: verifier)")
    sub_oracle = p_oracle.add_subparsers(dest="oracle_cmd", required=True)
    p_ov = sub_oracle.add_parser("verify", help="Run independent oracle verification on a worktree")
    p_ov.add_argument("--worktree", default=".")
    p_ov.add_argument("--verifier-cmd", "--oracle-cmd", dest="oracle_cmd", required=True, help="Independent verification command (alias: --oracle-cmd)")
    p_ov.add_argument("--base-commit", default=None)
    p_ov.add_argument("--holdout-dir", default=None)
    p_ov.add_argument("--timeout-sec", type=int, default=300)
    p_ov.set_defaults(handler=cmd_oracle_verify, _cmd_path="oracle verify")

    # ===== ledger =====
    p_ledger = sub.add_parser("ledger", help="USD hard/soft budget ledger")
    p_ledger.add_argument("--db", default=None)
    sub_ledger = p_ledger.add_subparsers(dest="ledger_cmd", required=True)
    p_ls = sub_ledger.add_parser("show", help="Show goal budget snapshot and spend breakdown")
    p_ls.add_argument("--goal-id", required=True)
    p_ls.set_defaults(handler=cmd_ledger_show, _cmd_path="ledger show")

    # ===== registry =====
    p_reg = sub.add_parser("registry", help="Cross-run qualified verification tool registry (HarnessGym)")
    p_reg.add_argument("--registry-dir", default=None)
    sub_reg = p_reg.add_subparsers(dest="registry_cmd", required=True)

    p_rl = sub_reg.add_parser("list", help="List qualified verification tools")
    p_rl.add_argument("--all", action="store_true")
    p_rl.set_defaults(handler=cmd_registry_list, _cmd_path="registry list")

    p_rr = sub_reg.add_parser("register", help="Register a candidate verification tool")
    p_rr.add_argument("--name", required=True)
    p_rr.add_argument("--script", required=True)
    p_rr.add_argument("--test-cmd", required=True)
    p_rr.add_argument("--description", required=True)
    p_rr.set_defaults(handler=cmd_registry_register, _cmd_path="registry register")

    p_rq = sub_reg.add_parser("qualify", help="Qualify a candidate tool inside an isolated sandbox")
    p_rq.add_argument("--name", required=True)
    p_rq.add_argument("--test-cmd", default=None, help="Trusted verifier override test command")
    p_rq.set_defaults(handler=cmd_registry_qualify, _cmd_path="registry qualify")

    # ===== router =====
    p_rtr = sub.add_parser("router", help="Multi-vendor agent harness and model router (20+ built-in profiles)")
    sub_rtr = p_rtr.add_subparsers(dest="router_cmd", required=True)
    p_rtrl = sub_rtr.add_parser("list", help="List built-in and custom agent/model profiles with readiness status")
    p_rtrl.set_defaults(handler=cmd_router_list, _cmd_path="router list")
    p_rtrp = sub_rtr.add_parser("probe", help="Passively probe first-class NativeWorker CLI/ACP capabilities (zero MCP cold boot)")
    p_rtrp.add_argument("--provider", default=None, help="Optional single provider (antigravity|codex|claude|orca|t3|mcode)")
    p_rtrp.set_defaults(handler=cmd_router_probe, _cmd_path="router probe")

    # ===== bench =====
    p_bn = sub.add_parser("bench", help="Run Kapi diagnostic & verification calibration benchmarks")
    sub_bn = p_bn.add_subparsers(dest="bench_cmd", required=True)
    p_bnr = sub_bn.add_parser("run", help="Execute deterministic local sandbox diagnostic slice")
    p_bnr.set_defaults(handler=cmd_bench_run, _cmd_path="bench run")
    p_bnv = sub_bn.add_parser("verify", help="Execute >=36-case offline Verification & Adjudication Calibration Benchmark (precision/recall/false-green/p95)")
    p_bnv.set_defaults(handler=cmd_bench_verify, _cmd_path="bench verify")

    # ===== workspace =====
    p_ws = sub.add_parser("workspace", help="Multi-repo virtual project workspace coordinator (Arch A)")
    p_ws.add_argument("--dir", dest="ws_dir", default=".", help="Workspace root directory (default: .)")
    p_ws.add_argument("--db", dest="ws_db", default=None, help="Override workspace SQLite state DB path")
    sub_ws = p_ws.add_subparsers(dest="workspace_cmd", required=True)

    p_wsi = sub_ws.add_parser("init", help="Generate .kapi/workspace.toml from discovered child Git repos")
    p_wsi.add_argument("--name", default=None)
    p_wsi.add_argument("--force", action="store_true")
    p_wsi.set_defaults(handler=cmd_workspace_init, _cmd_path="workspace init")

    p_wss = sub_ws.add_parser("status", help="Show aggregated status across all repositories in the workspace")
    p_wss.set_defaults(handler=cmd_workspace_status, _cmd_path="workspace status")

    p_wsg = sub_ws.add_parser("goal", help="Preview or launch coordinated per-repo v3 Goals across the workspace")
    p_wsg.add_argument("--change", required=True, help="OpenSpec change ID shared across workspace repos")
    p_wsg.add_argument("--generator", "--worker", dest="generator", default=None)
    p_wsg.add_argument("--verifier", default=None)
    p_wsg.add_argument("--runtime", dest="execution_runtime", choices=["auto", "local", "orca"], default="auto")
    p_wsg.add_argument("--budget-policy", choices=["observe", "soft", "hard"], default=None)
    p_wsg.add_argument("--total-budget-usd", type=float, default=None)
    p_wsg.add_argument("--daily-budget-usd", type=float, default=None)
    p_wsg.add_argument("--skip-preflight", action="store_true")
    p_wsg.add_argument("--yes", action="store_true")
    p_wsg.add_argument("--host", dest="caller", choices=host.HOST_CHOICES, default=None)
    p_wsg.set_defaults(handler=cmd_workspace_goal, _cmd_path="workspace goal")

    p_wsv = sub_ws.add_parser("verify", help="Run cross-repo read-only verification and record composite checkpoint")
    p_wsv.add_argument("--ws-goal-id", default=None)
    p_wsv.add_argument("--verifier", default=None)
    p_wsv.add_argument("--generator", default=None)
    p_wsv.add_argument("--timeout-sec", type=int, default=300)
    p_wsv.set_defaults(handler=cmd_workspace_verify, _cmd_path="workspace verify")

    p_wsd = sub_ws.add_parser("digest", help="Output unified multi-repo Executive Digest")
    p_wsd.add_argument("--ws-goal-id", default=None)
    p_wsd.set_defaults(handler=cmd_workspace_digest, _cmd_path="workspace digest")

    # ===== serve (Tier 1 Always-On Daemon + Authenticated Mobile Control Plane) =====
    p_srv = sub.add_parser("serve", help="Run always-on Kapi daemon + authenticated mobile Mission Control HTTP server (0 external deps)")
    p_srv.add_argument("--db", default=None)
    p_srv.add_argument("--goal-id", default=None)
    p_srv.add_argument("--bind", default="127.0.0.1", help="Bind IP (loopback or private/Tailscale IP; default: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument("--token", default=None, help="Bearer token (prefer KAPI_CONTROL_PLANE_TOKEN or --token-file)")
    p_srv.add_argument("--token-file", default=None, help="Path to 0600 token file (default: ~/.kapi/control-plane.token)")
    p_srv.add_argument("--init-token", action="store_true", help="Create a 0600 control-plane token file if missing")
    p_srv.add_argument("--allow-unsafe-bind", action="store_true", help="Allow 0.0.0.0/public bind (still requires strong token)")
    p_srv.add_argument("--max-budget-bump-usd", type=float, default=200.0)
    p_srv.add_argument("--no-daemon", action="store_true", help="Serve mobile Control Plane HTTP API only (no scheduler loop)")
    p_srv.add_argument("--poll-sec", type=float, default=5.0)
    p_srv.add_argument("--max-goal-workers", type=int, default=4, help="Max concurrent goal/task workers (default: 4)")
    p_srv.add_argument("--sync", action="store_true", help="Fallback to synchronous single-threaded scheduler loop")
    p_srv.add_argument("--notify-config", default=None, help="Optional path to notify.toml (default: ~/.kapi/notify.toml)")
    p_srv.add_argument("--quiet", action="store_true")
    p_srv.set_defaults(handler=cmd_serve, _cmd_path="serve")

    # ===== notify (Transactional Outbox & Channels) =====
    p_ntf = sub.add_parser("notify", help="Inspect, test, or drain Kapi mobile push notifications (ntfy / Lark / Webhook)")
    p_ntf.add_argument("--db", default=None)
    p_ntf.add_argument("--config", dest="notify_config", default=None)
    sub_ntf = p_ntf.add_subparsers(dest="notify_cmd", required=True)

    p_ntf_st = sub_ntf.add_parser("status", help="Show redacted notification config and recent outbox rows")
    p_ntf_st.add_argument("--goal-id", default=None)
    p_ntf_st.add_argument("--status", default=None)
    p_ntf_st.set_defaults(handler=cmd_notify_status, _cmd_path="notify status")

    p_ntf_test = sub_ntf.add_parser("test", help="Send a test alert to all configured channels")
    p_ntf_test.add_argument("--message", default="Kapi v1.3.0 mobile notification test ping")
    p_ntf_test.set_defaults(handler=cmd_notify_test, _cmd_path="notify test")

    p_ntf_drain = sub_ntf.add_parser("drain", help="Manually drain due rows from notification_outbox")
    p_ntf_drain.add_argument("--limit", type=int, default=20)
    p_ntf_drain.set_defaults(handler=cmd_notify_drain, _cmd_path="notify drain")

    # ===== service (Mac Mini launchd / systemd / docker-compose) =====
    p_svc = sub.add_parser("service", help="Render or manage always-on Mac Mini launchd / systemd / Docker Compose services")
    p_svc.add_argument("--db", default=None)
    sub_svc = p_svc.add_subparsers(dest="service_cmd", required=True)

    p_svc_ren = sub_svc.add_parser("render", help="Render a secret-free service definition to stdout")
    p_svc_ren.add_argument("--target", choices=["launchd", "systemd", "docker-compose"], default="launchd")
    p_svc_ren.add_argument("--label", default="default")
    p_svc_ren.add_argument("--bind", default="127.0.0.1")
    p_svc_ren.add_argument("--port", type=int, default=8765)
    p_svc_ren.add_argument("--poll-sec", type=float, default=5.0)
    p_svc_ren.add_argument("--no-control-plane", action="store_true")
    p_svc_ren.set_defaults(handler=cmd_service_render, _cmd_path="service render")

    p_svc_ins = sub_svc.add_parser("install", help="Install and load a Mac Mini macOS LaunchAgent plist")
    p_svc_ins.add_argument("--label", default="default")
    p_svc_ins.add_argument("--bind", default="127.0.0.1")
    p_svc_ins.add_argument("--port", type=int, default=8765)
    p_svc_ins.add_argument("--poll-sec", type=float, default=5.0)
    p_svc_ins.add_argument("--no-control-plane", action="store_true")
    p_svc_ins.add_argument("--token-file", default=None)
    p_svc_ins.add_argument("--notify-config", default=None)
    p_svc_ins.add_argument("--no-load", action="store_true")
    p_svc_ins.set_defaults(handler=cmd_service_install, _cmd_path="service install")

    p_svc_un = sub_svc.add_parser("uninstall", help="Unload and remove a Mac Mini macOS LaunchAgent plist")
    p_svc_un.add_argument("--label", default="default")
    p_svc_un.set_defaults(handler=cmd_service_uninstall, _cmd_path="service uninstall")

    p_svc_st = sub_svc.add_parser("status", help="Check Mac Mini macOS LaunchAgent installation & load status")
    p_svc_st.add_argument("--label", default="default")
    p_svc_st.set_defaults(handler=cmd_service_status, _cmd_path="service status")

    # ===== task (Host-Native Subagent / Swarm Driver Mode across AGY / Codex / Claude / Orca) =====
    p_task = sub.add_parser(
        "task",
        help="Host-native subagent/swarm task primitives (checkout -> native subagent -> submit -> independent Oracle & Merge Queue)",
    )
    p_task.add_argument("--db", default=None)
    sub_task = p_task.add_subparsers(dest="task_cmd", required=True)

    p_tn = sub_task.add_parser("next", help="List DAG-ready tasks selectable for parallel native subagent fan-out")
    p_tn.add_argument("--goal-id", required=True)
    p_tn.add_argument("--max", dest="max_count", type=int, default=None)
    p_tn.set_defaults(handler=cmd_task_next, _cmd_path="task next")

    p_tc = sub_task.add_parser("checkout", help="Claim a ready task, prepare isolated worktree + scratch_dir, and emit subagent prompt")
    p_tc.add_argument("--goal-id", required=True)
    p_tc.add_argument("--task-id", default=None)
    p_tc.add_argument("--worker", "--generator", dest="worker_profile", default=None)
    p_tc.add_argument("--lease-sec", type=float, default=1800.0)
    p_tc.add_argument("--host", dest="caller", choices=host.HOST_CHOICES, default=None)
    p_tc.set_defaults(handler=cmd_task_checkout, _cmd_path="task checkout")

    p_th = sub_task.add_parser("heartbeat", help="Renew an active host-native attempt lease with worktree progress digest")
    p_th.add_argument("--goal-id", required=True)
    p_th.add_argument("--attempt-id", required=True)
    p_th.add_argument("--lease-token", required=True)
    p_th.add_argument("--lease-sec", type=float, default=1800.0)
    p_th.set_defaults(handler=cmd_task_heartbeat, _cmd_path="task heartbeat")

    p_ts = sub_task.add_parser("submit", help="Seal worktree, destroy scratch, run independent Oracle + cross-vendor review + Merge Queue")
    p_ts.add_argument("--goal-id", required=True)
    p_ts.add_argument("--attempt-id", required=True)
    p_ts.add_argument("--lease-token", required=True)
    p_ts.add_argument("--notify-config", default=None)
    p_ts.add_argument("--input-tokens", type=int, default=None, help="Optional host-measured input tokens")
    p_ts.add_argument("--output-tokens", type=int, default=None, help="Optional host-measured output tokens")
    p_ts.add_argument("--actual-usd", type=float, default=None, help="Optional host-measured USD spend")
    p_ts.add_argument("--auto-finalize", action="store_true", help="Automatically run final verification when the last code task promotes")
    p_ts.set_defaults(handler=cmd_task_submit, _cmd_path="task submit")

    p_tf = sub_task.add_parser("finalize", help="Run final clean-checkout Oracle + cross-vendor review for a host-native goal")
    p_tf.add_argument("--goal-id", required=True)
    p_tf.set_defaults(handler=cmd_task_finalize, _cmd_path="task finalize")

    p_ta = sub_task.add_parser("abort", help="Abort an in-flight host-native attempt and clean up scratch + worktree")
    p_ta.add_argument("--goal-id", required=True)
    p_ta.add_argument("--attempt-id", required=True)
    p_ta.add_argument("--lease-token", required=True)
    p_ta.add_argument("--reason", default="host_subagent_aborted")
    p_ta.set_defaults(handler=cmd_task_abort, _cmd_path="task abort")

    p_tr = sub_task.add_parser("add-remediation", help="Attach a host-authorized fix task after a rejected final/review attempt")
    p_tr.add_argument("--goal-id", required=True)
    p_tr.add_argument("--from-attempt", dest="source_attempt_id", required=True)
    p_tr.add_argument("--subject", required=True)
    p_tr.add_argument("--description", required=True)
    p_tr.add_argument("--write-scope", action="append", default=None)
    p_tr.add_argument("--scenario", action="append", default=[])
    p_tr.add_argument("--revision", type=int, default=None)
    p_tr.add_argument("--max-remediations", type=int, default=3)
    p_tr.add_argument("--request-id", default=None)
    p_tr.set_defaults(handler=cmd_task_add_remediation, _cmd_path="task add-remediation")

    # ===== gate (One-Shot Zero-Trust Fast-Track Gate, v2.3.0 → v3.0.0) =====
    p_gate = sub.add_parser("gate", help="One-shot zero-trust verification on current branch (clean checkout Oracle + anti-tamper + impact map + optional cross-vendor/panel review)")
    p_gate.add_argument("--repo", default=".", help="Repository path (default: cwd)")
    p_gate.add_argument("--base", dest="base_ref", default=None, help="Base commit/branch for diff & anti-tamper check (default: merge-base with main)")
    p_gate.add_argument("--verify-config", default=None, help="Repo-relative path to `.kapi/verify.toml`")
    p_gate.add_argument("--test-cmd", default=None, help="Fallback verification command")
    p_gate.add_argument("--auto-deps", action="store_true", help="Auto-enable isolated CoW dep cache for JS/TS lockfiles")
    p_gate.add_argument("--review", dest="review_engine", default="off",
                        help="Optional cross-vendor read-only review profile (off|codex|claude|agy|agy-claude or custom v3-router.toml profile)")
    p_gate.add_argument("--review-model", dest="review_model", default=None,
                        help="Optional explicit model override for --review profile (e.g. claude-opus-5-5-high, gemini-4-carbon-high, gpt-6.2)")
    p_gate.add_argument("--panel", dest="panel_mode", choices=["off", "auto", "heterogeneous"], default=None,
                        help="Risk-gated heterogeneous cross-model review panel (off|auto|heterogeneous; defaults to auto when --review is enabled, off otherwise)")
    p_gate.add_argument("--review-effort", dest="review_effort", choices=["auto", "low", "medium", "high"], default="auto",
                        help="Reasoning effort for cross-vendor reviewer (auto escalates to high on high-risk security/storage/auth diffs)")
    p_gate.add_argument("--deep", dest="deep_review", action="store_true",
                        help="Run parallel dual-lens read-only review (correctness + adversarial security/fail-open/sibling sweep)")
    p_gate.add_argument("--empirical", action="store_true",
                        help="Enable L2/E3 empirical verification scratchpad & bounded controlled probes for disputed high findings")
    p_gate.add_argument("--no-secret-scan", dest="no_secret_scan", action="store_true",
                        help="Disable default diff-scoped secret scan gate (enabled by default)")
    p_gate.add_argument("--mutate", dest="mutate_mode", choices=["off", "sampled", "full"], default="off",
                        help="Opt-in deep-lane diff-scoped mutation testing (off|sampled|full; advisory + Ratchet hardening candidates)")
    p_gate.add_argument("--mutant-budget", dest="mutant_budget", type=int, default=12,
                        help="Max mutants per run in --mutate sampled mode (default: 12)")
    p_gate.add_argument("--preflight", action="store_true",
                        help="Non-mutating advisory verification on dirty working tree (ephemeral snapshot; permanently stamped merge_eligible=false)")
    p_gate.add_argument("--review-only", dest="review_only", action="store_true",
                        help="Skip Oracle test suite and run fast-track anti-tamper + impact map + cross-vendor review (advisory only; permanently stamped merge_eligible=false)")
    p_gate.add_argument("--sequential-review", dest="sequential_review", action="store_true",
                        help="Run Oracle before starting review instead of default parallel Oracle+Review execution")
    p_gate.add_argument("--focus", dest="focus_text", default=None, help="Directed verification checklist injected into cross-vendor reviewer prompt")
    p_gate.add_argument("--focus-file", dest="focus_file", default=None, help="Path to markdown/text directed verification checklist file")
    p_gate.add_argument("--format", dest="output_format", choices=["json", "markdown"], default="json",
                        help="Output format (default: json; markdown prints human/agent-readable report)")
    p_gate.add_argument("--intent", dest="intent_text", default=None, help="Short authoritative acceptance intent brief")
    p_gate.add_argument("--intent-file", dest="intent_file", default=None, help="Path to markdown/text intent or acceptance brief file")
    p_gate.add_argument("--spec", dest="spec_change", default=None, help="OpenSpec change ID under openspec/changes/<id>/")
    p_gate.add_argument("--no-auto-changed-tests", dest="no_auto_changed_tests", action="store_true",
                        help="Disable automatic clean-checkout execution of newly added/modified test files omitted from narrowed verify.toml")
    p_gate.add_argument("--author-vendor", default=None, help="Author vendor name (enforces cross-vendor orthogonality when --review is enabled)")
    p_gate.add_argument("--protected-path", action="append", default=[], help="Extra protected path(s) that must not be modified in base..HEAD")
    p_gate.add_argument("--allow-kapi-source-edits", action="store_true", help="Allow edits to src/kapi/**")
    p_gate.add_argument("--allow-unreviewed", action="store_true", help="Explicitly waive independent review even after a prior review failure in the same gate session")
    p_gate.set_defaults(handler=cmd_gate, _cmd_path="gate")

    # ===== converge (Explicit Bounded Verify -> Fix -> Re-Verify Loop, v3.0.0 → v3.1.0) =====
    p_conv = sub.add_parser("converge", help="Explicit bounded verify -> fix -> re-verify convergence loop in an isolated branch/worktree (never auto-merges)")
    p_conv.add_argument("--repo", default=".", help="Repository path (default: cwd)")
    p_conv.add_argument("--base", dest="base_ref", default=None, help="Base commit/branch for verification")
    p_conv.add_argument("--fixer", dest="fixer", choices=["codex", "claude", "agy"], default=None,
                        help="Built-in first-class fixer preset (codex|claude|agy; enforces cross-vendor isolation against --review)")
    p_conv.add_argument("--fixer-cmd", dest="fixer_cmd", default=None, help="Custom shell command invoked on each remediation round with KAPI_REMEDIATION_FILE env var")
    p_conv.add_argument("--max-rounds", dest="max_rounds", type=int, default=2, help="Maximum bounded remediation rounds (default: 2, hard cap: 3)")
    p_conv.add_argument("--verify-config", default=None, help="Repo-relative path to `.kapi/verify.toml`")
    p_conv.add_argument("--test-cmd", default=None, help="Fallback verification command")
    p_conv.add_argument("--auto-deps", action="store_true")
    p_conv.add_argument("--review", dest="review_engine", default="off")
    p_conv.add_argument("--panel", dest="panel_mode", choices=["off", "auto", "heterogeneous"], default=None,
                        help="Risk-gated heterogeneous cross-model review panel (off|auto|heterogeneous; defaults to auto when --review is enabled, off otherwise)")
    p_conv.add_argument("--review-effort", dest="review_effort", choices=["auto", "low", "medium", "high"], default="auto")
    p_conv.add_argument("--sequential-review", dest="sequential_review", action="store_true")
    p_conv.add_argument("--deep", dest="deep_review", action="store_true")
    p_conv.add_argument("--empirical", action="store_true")
    p_conv.add_argument("--intent", dest="intent_text", default=None)
    p_conv.add_argument("--intent-file", dest="intent_file", default=None)
    p_conv.add_argument("--spec", dest="spec_change", default=None)
    p_conv.add_argument("--focus", dest="focus_text", default=None)
    p_conv.add_argument("--focus-file", dest="focus_file", default=None)
    p_conv.add_argument("--format", dest="output_format", choices=["json", "markdown"], default="json")
    p_conv.add_argument("--author-vendor", default=None)
    p_conv.add_argument("--protected-path", action="append", default=[])
    p_conv.add_argument("--allow-kapi-source-edits", action="store_true")
    p_conv.add_argument("--keep-worktree", action="store_true", help="Keep isolated convergence worktree on disk after completion")
    p_conv.set_defaults(handler=cmd_converge, _cmd_path="converge")

    # ===== gc (Safe Systemic Garbage Collection, v2.2.0) =====
    p_gc_cmd = sub.add_parser("gc", help="Safely inspect or reclaim stale Kapi worktrees, scratch files, and tmp DBs (dry-run by default)")
    p_gc_cmd.add_argument("--apply", action="store_true", help="Actually delete eligible stale resources (default: dry-run preview)")
    p_gc_cmd.add_argument("--include-paused", action="store_true", help="Also reclaim worktrees belonging to paused goals")
    p_gc_cmd.add_argument("--include-stale-active", action="store_true", help="Also reclaim unlocked zombie worktrees/scratch of active goals whose leases expired past --stale-lease-hours")
    p_gc_cmd.add_argument("--include-orphans", action="store_true", help="Also reclaim orphan worktree dirs missing from all DBs")
    p_gc_cmd.add_argument("--include-tmp-dbs", action="store_true", help="Also reclaim pytest/tmp leftover DB dirs under ~/.kapi/v3/")
    p_gc_cmd.add_argument("--older-than-hours", type=float, default=0.0, help="Only reclaim paused/orphan items older than N hours")
    p_gc_cmd.add_argument("--stale-lease-hours", type=float, default=24.0, help="Lease expiry age threshold (hours) for --include-stale-active (default: 24)")
    p_gc_cmd.set_defaults(handler=cmd_gc, _cmd_path="gc")

    # ===== node (Cross-Node Remote Registry & Probe, v1.4.0) =====
    p_node = sub.add_parser("node", help="Manage secret-free remote always-on Kapi nodes (~/.kapi/nodes.toml)")
    p_node.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    sub_node = p_node.add_subparsers(dest="node_cmd", required=True)

    p_na = sub_node.add_parser("add", help="Register or update a remote always-on Kapi node")
    p_na.add_argument("name", help="Short node name (e.g. macmini-1)")
    p_na.add_argument("--transport", required=True, choices=["orca_paired", "ssh", "http"])
    p_na.add_argument("--orca-env", default="", help="Orca paired environment name (required for orca_paired)")
    p_na.add_argument("--ssh", default="", help="SSH destination user@host (required for ssh)")
    p_na.add_argument("--remote-repo", default="", help="Default repository root path on the remote node")
    p_na.add_argument("--remote-runtime", choices=["local", "orca"], default="local")
    p_na.add_argument("--control-plane-url", default="", help="Control plane URL (required for http)")
    p_na.add_argument("--token-env", default="", help="Environment variable holding Bearer token (never inline token)")
    p_na.add_argument("--generator", default="", help="Default generator profile on this node")
    p_na.add_argument("--verifier", default="", help="Default verifier profile on this node")
    p_na.add_argument("--db-path", default="", help="Optional remote SQLite DB path")
    p_na.add_argument("--allow-unsafe-host", action="store_true", help="Allow non-private/non-Tailscale control plane host")
    p_na.add_argument("--nodes-file", default=argparse.SUPPRESS)
    p_na.set_defaults(handler=cmd_node_add, _cmd_path="node add")

    p_nl = sub_node.add_parser("list", help="List all registered remote nodes")
    p_nl.add_argument("--nodes-file", default=argparse.SUPPRESS)
    p_nl.set_defaults(handler=cmd_node_list, _cmd_path="node list")

    p_np = sub_node.add_parser("probe", help="Probe a remote node's scheduler liveness, repo identity, and profiles")
    p_np.add_argument("name", help="Registered node name or ad-hoc spec (orca:<env>, ssh:<host>, http(s)://...)")
    p_np.add_argument("--repo", default=".")
    p_np.add_argument("--remote-repo", default=None)
    p_np.add_argument("--generator", default=None)
    p_np.add_argument("--verifier", default=None)
    p_np.add_argument("--remote-runtime", choices=["local", "orca"], default=None)
    p_np.add_argument("--nodes-file", default=argparse.SUPPRESS)
    p_np.set_defaults(handler=cmd_node_probe, _cmd_path="node probe")

    p_nr = sub_node.add_parser("rm", help="Remove a registered remote node")
    p_nr.add_argument("name", help="Registered node name to remove")
    p_nr.add_argument("--nodes-file", default=argparse.SUPPRESS)
    p_nr.set_defaults(handler=cmd_node_rm, _cmd_path="node rm")

    # ===== remote (Destination Server-Side Handlers, invoked by SSH/Orca transports) =====
    p_rem = sub.add_parser("remote", help="Destination-side remote node handlers (probe, accept, status, cancel, export-bundle)")
    p_rem.add_argument("--db", default=None, help="Override SQLite goal store path")
    sub_rem = p_rem.add_subparsers(dest="remote_cmd", required=True)

    p_rp = sub_rem.add_parser("probe", help="Probe destination node readiness and repo identity")
    p_rp.add_argument("--repo", default=None, help="Destination repository root path (or pass via stdin JSON)")
    p_rp.add_argument("--db", default=argparse.SUPPRESS)
    p_rp.add_argument("--json", dest="json_stdin", action="store_true", help="Read JSON arguments from stdin")
    p_rp.add_argument("--expected-repo-key", default=None)
    p_rp.add_argument("--expected-base-sha", default=None)
    p_rp.add_argument("--generator", default=None)
    p_rp.add_argument("--verifier", default=None)
    p_rp.add_argument("--remote-runtime", choices=["local", "orca"], default=None)
    p_rp.add_argument("--no-require-scheduler", action="store_true")
    p_rp.set_defaults(handler=cmd_remote_probe, _cmd_path="remote probe")

    p_ra = sub_rem.add_parser("accept", help="Idempotently accept and launch a remotely submitted Goal")
    p_ra.add_argument("--db", default=argparse.SUPPRESS)
    p_ra.add_argument("--json", dest="json_stdin", action="store_true", help="Read JSON submission payload from stdin")
    p_ra.add_argument("--payload-file", default=None, help="Path to JSON submission payload file, or '-' for stdin")
    p_ra.add_argument("--no-require-scheduler", action="store_true")
    p_ra.add_argument("--skip-preflight", action="store_true")
    p_ra.set_defaults(handler=cmd_remote_accept, _cmd_path="remote accept")

    p_rs = sub_rem.add_parser("status", help="Return authoritative Goal status on destination node")
    p_rs.add_argument("--goal-id", default=None)
    p_rs.add_argument("--db", default=argparse.SUPPRESS)
    p_rs.add_argument("--json", dest="json_stdin", action="store_true")
    p_rs.set_defaults(handler=cmd_remote_status, _cmd_path="remote status")

    p_rc = sub_rem.add_parser("cancel", help="Pause/cancel a Goal on destination node with CAS revision check")
    p_rc.add_argument("--goal-id", default=None)
    p_rc.add_argument("--revision", type=int, default=None)
    p_rc.add_argument("--reason", default=None)
    p_rc.add_argument("--db", default=argparse.SUPPRESS)
    p_rc.add_argument("--json", dest="json_stdin", action="store_true")
    p_rc.set_defaults(handler=cmd_remote_cancel, _cmd_path="remote cancel")

    p_re = sub_rem.add_parser("export-bundle", help="Export verified checkpoint or goal_branch commit as base64 git bundle")
    p_re.add_argument("--goal-id", default=None)
    p_re.add_argument("--db", default=argparse.SUPPRESS)
    p_re.add_argument("--json", dest="json_stdin", action="store_true")
    p_re.set_defaults(handler=cmd_remote_export_bundle, _cmd_path="remote export-bundle")

    p_rdec = sub_rem.add_parser("decisions", help="Project this destination node's authoritative store into Hub inbox items")
    p_rdec.add_argument("--goal-id", default=None)
    p_rdec.add_argument("--no-delivered", action="store_true")
    p_rdec.add_argument("--db", default=argparse.SUPPRESS)
    p_rdec.add_argument("--json", dest="json_stdin", action="store_true")
    p_rdec.set_defaults(handler=cmd_remote_decisions, _cmd_path="remote decisions")

    p_rdo = sub_rem.add_parser("decide", help="Execute an authoritative CAS Hub decision on this destination node")
    p_rdo.add_argument("--db", default=argparse.SUPPRESS)
    p_rdo.add_argument("--payload-file", default=None, help="Path to JSON decision payload file, or '-' for stdin")
    p_rdo.add_argument("--json", dest="json_stdin", action="store_true")
    p_rdo.set_defaults(handler=cmd_remote_decide, _cmd_path="remote decide")

    # ===== hub (Federated Human Decision Hub, v1.5.0) =====
    p_hub = sub.add_parser("hub", help="Run federated Human Decision Hub web server across registered local stores and remote nodes")
    p_hub.add_argument("--bind", default="127.0.0.1", help="Bind IP (loopback or private/Tailscale IP; default: 127.0.0.1)")
    p_hub.add_argument("--port", type=int, default=8765)
    p_hub.add_argument("--token", default=None, help="Bearer token (prefer KAPI_CONTROL_PLANE_TOKEN or --token-file)")
    p_hub.add_argument("--token-file", default=None, help="Path to 0600 token file (default: ~/.kapi/control-plane.token)")
    p_hub.add_argument("--init-token", action="store_true", help="Create a 0600 token file if missing")
    p_hub.add_argument("--all-nodes", action="store_true", help="Include configured remote nodes from ~/.kapi/nodes.toml")
    p_hub.add_argument("--allow-unsafe-bind", action="store_true", help="Allow 0.0.0.0/public bind (requires strong token)")
    p_hub.add_argument("--registry", default=None, help="Override ~/.kapi/hub.toml path")
    p_hub.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_hub.add_argument("--max-budget-bump-usd", type=float, default=200.0)
    p_hub.set_defaults(handler=cmd_hub, _cmd_path="hub")

    # ===== inbox (Federated Human Attention Inbox & Owner-Routed Decisions, v1.5.0) =====
    p_inb = sub.add_parser("inbox", help="List prioritized human decisions/deliverables or execute an owner-routed CAS decision")
    p_inb.add_argument("--all-nodes", action="store_true", help="Include configured remote nodes from ~/.kapi/nodes.toml")
    p_inb.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON")
    p_inb.add_argument("--no-delivered", action="store_true", help="Exclude P2 verified deliverables")
    p_inb.add_argument("--goal-id", default=None, help="Filter inbox items to a single goal_id")
    p_inb.add_argument("--db", default=None, help="Restrict local scan to a specific SQLite DB path")
    p_inb.add_argument("--registry", default=None, help="Override ~/.kapi/hub.toml path")
    p_inb.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_inb.set_defaults(handler=cmd_inbox, _cmd_path="inbox")

    sub_inb = p_inb.add_subparsers(dest="inbox_cmd", required=False)
    p_inb_dec = sub_inb.add_parser("decide", help="Execute an owner-routed CAS decision (verifies revision, facts_digest, and command idempotency)")
    p_inb_dec.add_argument("--goal-id", required=True)
    p_inb_dec.add_argument("--decision", required=True, choices=["approved", "rejected", "resume", "retry_failed", "pause"])
    p_inb_dec.add_argument("--revision", type=int, required=True)
    p_inb_dec.add_argument("--idempotency-key", required=True)
    p_inb_dec.add_argument("--approval-id", "--decision-id", dest="approval_id", default=None)
    p_inb_dec.add_argument("--item-id", default=None)
    p_inb_dec.add_argument("--node", default="local")
    p_inb_dec.add_argument("--db", default=argparse.SUPPRESS)
    p_inb_dec.add_argument("--registry", default=argparse.SUPPRESS)
    p_inb_dec.add_argument("--nodes-file", default=argparse.SUPPRESS)
    p_inb_dec.add_argument("--facts-digest", default=None)
    p_inb_dec.add_argument("--add-budget-usd", "--add-total-budget-usd", dest="add_budget_usd", type=float, default=None)
    p_inb_dec.add_argument("--add-daily-budget-usd", type=float, default=None)
    p_inb_dec.add_argument("--add-rounds", "--add-max-rounds", dest="add_rounds", type=int, default=None)
    p_inb_dec.add_argument("--retry-failed", action="store_true")
    p_inb_dec.add_argument("--switch-generator", default=None, help="Atomically switch goal generator_profile on approval (enforces cross-vendor orthogonality)")
    p_inb_dec.add_argument("--no-resume", action="store_true")
    p_inb_dec.add_argument("--note", default="")
    p_inb_dec.add_argument("--host", dest="caller", choices=host.HOST_CHOICES, default=None)
    p_inb_dec.set_defaults(handler=cmd_inbox_decide, _cmd_path="inbox decide")

    # ===== mcp (Ultra-Thin Stdio JSON-RPC 2.0 MCP Server, v1.5.0) =====
    p_mcp = sub.add_parser("mcp", help="Run ultra-thin pure-stdlib JSON-RPC 2.0 stdio MCP server (5 read/propose tools, zero silent approval)")
    p_mcp.add_argument("--db", default=None, help="Default SQLite goal store path")
    p_mcp.add_argument("--registry", default=None, help="Override ~/.kapi/hub.toml path")
    p_mcp.add_argument("--nodes-file", default=None, help="Override ~/.kapi/nodes.toml path")
    p_mcp.add_argument("--readonly", action="store_true", help="Strict zero-write read-only MCP mode (lists advisories only; forbids all SQLite writes)")
    p_mcp.add_argument("--advisor", action="store_true", help="Scoped Layer-5 advisor MCP mode (read + kapi_goal_advise write with pinned source; forbids kapi_task_submit)")
    p_mcp.add_argument("--advisor-source", default=None, help="Pinned advisory source identity in --advisor mode (default: advisor-mcp)")
    p_mcp.add_argument("--gate", action="store_true", help="Opt-in expose `kapi_gate_run`, `kapi_gate_status`, and `kapi_project_pulse` MCP tools (default server stays at 5 core tools)")
    p_mcp.set_defaults(handler=cmd_mcp, _cmd_path="mcp")

    # ===== pulse (0-Token Live Project Situational Awareness Card, v3.2.0) =====
    p_pulse = sub.add_parser("pulse", help="Read-only 0-token live project pulse (base freshness, sibling worktrees, unmerged branches, OpenSpec changes, recent gate receipts)")
    p_pulse.add_argument("--repo", default=".", help="Repository or worktree path (default: cwd)")
    p_pulse.add_argument("--base", dest="base_branch", default=None, help="Override base branch name (default: auto-detect origin/HEAD or main/master)")
    p_pulse.add_argument("--days", type=int, default=7, help="Lookback window in days for recent gate receipts (default: 7)")
    p_pulse.add_argument("--max-branches", dest="max_branches", type=int, default=12, help="Max recent local branches to list (default: 12)")
    p_pulse.add_argument("--format", dest="output_format", choices=["json", "markdown"], default="json", help="Output format (default: json)")
    p_pulse.set_defaults(handler=cmd_pulse, _cmd_path="pulse")

    # ===== start (Fresh-Base Sync + Isolated Worktree Creation, v3.2.0) =====
    p_ws_start = sub.add_parser("start", help="Fetch & fast-forward base branch (--ff-only), then create an isolated sibling worktree + branch rooted on latest base")
    p_ws_start.add_argument("branch", help="New feature/fix branch name to create")
    p_ws_start.add_argument("--repo", default=".", help="Repository or worktree path (default: cwd)")
    p_ws_start.add_argument("--base", dest="base_branch", default=None, help="Override base branch name (default: auto-detect)")
    p_ws_start.add_argument("--path", dest="worktree_path", default=None, help="Explicit worktree directory path (default: sibling <repo>-<branch-slug>)")
    p_ws_start.add_argument("--no-fetch", dest="no_fetch", action="store_true", help="Skip `git fetch --prune origin` (offline mode)")
    p_ws_start.add_argument("--no-pull-base", dest="no_pull_base", action="store_true", help="Skip updating local base branch before branching")
    p_ws_start.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview branch/worktree plan and pulse without mutating git state")
    p_ws_start.add_argument("--format", dest="output_format", choices=["json", "markdown"], default="json", help="Output format (default: json)")
    p_ws_start.set_defaults(handler=cmd_start, _cmd_path="start")

    # ===== land (Gate-Verified Merge, Base Sync & Worktree/Branch Cleanup, v3.2.0) =====
    p_land = sub.add_parser("land", help="Land a gate-verified branch into base: sync base (--ff-only), merge safely, remove secondary worktree, and delete merged branch")
    p_land.add_argument("--repo", default=".", help="Repository or worktree path (default: cwd)")
    p_land.add_argument("--branch", dest="target_branch", default=None, help="Target branch to land (default: current checked-out branch)")
    p_land.add_argument("--base", dest="base_branch", default=None, help="Target base branch (default: auto-detect main/master)")
    p_land.add_argument("--strategy", choices=["auto", "ff-only", "merge", "squash"], default="auto", help="Merge strategy (default: auto -> ff-only else --no-ff)")
    p_land.add_argument("--no-fetch", dest="no_fetch", action="store_true", help="Skip `git fetch --prune origin` (offline mode)")
    p_land.add_argument("--skip-gate-check", dest="skip_gate_check", action="store_true", help="Explicitly bypass passing merge_eligible `kapi gate` receipt check")
    p_land.add_argument("--keep-worktree", dest="keep_worktree", action="store_true", help="Keep secondary worktree directory after landing")
    p_land.add_argument("--keep-branch", dest="keep_branch", action="store_true", help="Keep local feature branch ref after landing")
    p_land.add_argument("--push", action="store_true", help="Push updated base branch to origin after landing (OFF by default)")
    p_land.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview landing eligibility and cleanup plan without mutating git state")
    p_land.set_defaults(handler=cmd_land, _cmd_path="land")


# ============================================================
# Handlers
# ============================================================


def cmd_goal_create(args: argparse.Namespace) -> None:
    try:
        root = _resolve_repo_root(args.repo)
        if args.change is not None:
            if not args.preview and not (args.expect_digest and (args.request_id or "").strip()):
                raise ValueError("confirm --change using --expect-digest and --request-id")
        elif any((args.preview, args.expect_digest, args.request_id, args.write_scope, args.parent_goal)):
            raise ValueError("OpenSpec options require --change")
        store = parent = None
        if args.parent_goal:
            store = _store_from_args(args)
            parent = store.get_goal(args.parent_goal)
        profiles = host.resolve_defaults(args, root, parent)
        if not args.change and args.write_scope:
            raise ValueError("--write-scope requires --change")
        roles, readiness = host.routing(
            args.generator,
            args.verifier,
            args.planner,
            args.verifier_review,
            args.budget_policy,
            profiles,
            execution_runtime=getattr(args, "execution_runtime", "local"),
        )
        if not args.change and readiness["worker"]["adapter"] == "handoff":
            raise ValueError("ZCode requires an OpenSpec goal")
        policy = dict(title=args.title, objective=args.objective, base_branch=args.base_branch,
                      total_budget_usd=args.total_budget_usd, daily_budget_usd=args.daily_budget_usd,
                      max_no_progress_rounds=args.max_no_progress, max_rounds=args.max_rounds,
                      generator_profile=roles["worker"]["name"],
                      verifier_profile=_router.resolve_profile(args.verifier, profiles).name,
                      planner_profile=roles.get("planner", {}).get("name"),
                      budget_policy=args.budget_policy, parent_goal=args.parent_goal)
        exec_rt = getattr(args, "execution_runtime", "local")
        max_conc = int(getattr(args, "max_concurrency", 1) or 1)
        if exec_rt != "local" or max_conc != 1:
            policy["execution_runtime"] = exec_rt
            policy["max_concurrency"] = max_conc
        common = dict(oracle_cmd=args.oracle_cmd, protected_paths=args.protected_path,
                      metric_direction=args.metric_direction, target_metric=args.target_metric,
                      verifier_review_mode=args.verifier_review, holdout_dir=args.holdout_dir)
        contract = None
        hashes = {}
        if args.change is not None:
            contract = contracts.compile_contract(
                root, args.change, base_branch=args.base_branch, **common, write_scopes=args.write_scope,
                expect_digest=args.expect_digest,
                policy={**policy, "roles": roles, "repo_root": str(root),
                    "holdout_reference": contracts.digest(args.holdout_dir) if args.holdout_dir else None},
            )
            if args.preview:
                preview = {k: v for k, v in contract.items() if k != "sources"}
                _io.emit({"ok": True, "preview": preview, "digest": contract["contract_digest"],
                          "request_id": args.request_id, "readiness": readiness,
                          "host": _resolved_caller(args), "environment": host.detect_environment()})
                return
            common["protected_paths"] = contract["protected_paths"]
        elif args.protected_path:
            hashes = _oracle.snapshot_protected_hashes(root, args.protected_path)
        store = store or _store_from_args(args)
        if parent:
            store.parent_revision = (parent["goal_id"], parent["revision"])
        goal_kwargs = dict(policy)
        goal_kwargs["execution_runtime"] = exec_rt
        goal_kwargs["max_concurrency"] = max_conc
        goal = store.create_goal(
            repo_root=root, **common, **goal_kwargs, protected_hashes=hashes, contract=contract,
            request_id=args.request_id, profile_hash=roles["worker"]["fingerprint"], host=_resolved_caller(args),
        )
        try:
            from . import lease_policy as _lease_policy

            _env_probe = host.detect_environment()
            _req_rt = getattr(args, "_requested_execution_runtime", None) or getattr(args, "execution_runtime", "local")
            _, _rt_res = _lease_policy.resolve_runtime_with_reason(_req_rt, _env_probe)
            _rt_res["resolved_runtime"] = exec_rt
            store.record_event(
                goal["goal_id"],
                "goal.provenance",
                _lease_policy.build_provenance_payload(
                    entrypoint="goal.create",
                    runtime_resolution=_rt_res,
                    effective_max_concurrency=max_conc,
                    budget_policy=args.budget_policy,
                    verifier_review=args.verifier_review,
                    generator_profile=policy["generator_profile"],
                    verifier_profile=policy["verifier_profile"],
                    caller_host=_resolved_caller(args),
                ),
            )
        except Exception:
            pass
        _io.emit({"ok": True, "goal": goal, "readiness": readiness})
    except Exception as exc:
        _io.emit_error("goal_create_failed", str(exc), exit_code=1)


def cmd_goal_set_worker(args):
    try:
        result = host.set_worker(_store_from_args(args), goal_id=args.goal_id, revision=args.revision,
                                 generator=args.generator, preview=args.preview, expect_digest=args.expect_digest)
        _io.emit({"ok": True, **result})
    except Exception as exc:
        _io.emit_error("set_worker_failed", str(exc), exit_code=1)


def cmd_goal_env(args: argparse.Namespace) -> None:
    _io.emit({"ok": True, "environment": host.detect_environment()})


def cmd_goal_from_spec(args: argparse.Namespace) -> None:
    from . import from_spec as _from_spec
    from . import remote_node as _remote_node

    try:
        root = _resolve_repo_root(args.repo)
        do_yes = bool(args.yes or args.run)
        if getattr(args, "node", None):
            if getattr(args, "no_section_barriers", False):
                raise ValueError("--no-section-barriers is not yet supported with --node remote submission; use explicit `depends_on: none` in tasks.md")
            nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
            receipts_path = Path(args.receipts_file).expanduser() if getattr(args, "receipts_file", None) else None
            node_cfg = _remote_node.resolve_node_spec(
                args.node,
                nodes_path=nodes_path,
                remote_repo_root=getattr(args, "remote_repo", None) or "",
                remote_runtime=getattr(args, "remote_runtime", None),
            )
            result = _remote_node.submit_goal_to_node(
                node=node_cfg,
                repo_root=root,
                change=args.change,
                generator=args.generator,
                verifier=args.verifier,
                verifier_review=args.verifier_review,
                budget_policy=args.budget_policy,
                remote_runtime=getattr(args, "remote_runtime", None),
                max_concurrency=args.max_concurrency,
                verify_config=args.verify_config,
                test_cmd=args.test_cmd,
                write_scopes=args.write_scope or None,
                submission_id=getattr(args, "submission_id", None),
                yes=do_yes,
                receipts_path=receipts_path,
            )
            _io.emit(result)
            return

        db = _resolve_db_path(args, root)
        result = _from_spec.launch_from_spec(
            repo_root=root,
            change=args.change,
            base_branch=args.base_branch,
            verify_config_rel=args.verify_config,
            test_cmd=args.test_cmd,
            protected_paths=args.protected_path or None,
            requires_bin=args.requires_bin or None,
            write_scopes=args.write_scope or None,
            generator=args.generator,
            verifier=args.verifier,
            verifier_review=args.verifier_review,
            budget_policy=args.budget_policy,
            total_budget_usd=args.total_budget_usd,
            daily_budget_usd=args.daily_budget_usd,
            max_rounds=args.max_rounds,
            max_no_progress=args.max_no_progress,
            execution_runtime=args.execution_runtime,
            max_concurrency=args.max_concurrency,
            yes=do_yes,
            db_path=db,
            caller_host=getattr(args, "caller", None),
            request_id=args.request_id,
            skip_preflight=bool(args.skip_preflight),
            allow_kapi_source_edits=bool(getattr(args, "allow_kapi_source_edits", False)),
            section_barriers=not bool(getattr(args, "no_section_barriers", False)),
            batch_by_section=bool(getattr(args, "batch_by_section", False)),
            auto_deps=bool(getattr(args, "auto_deps", False)),
            sync_base=bool(getattr(args, "sync_base", False)),
        )
        if not result.get("ok"):
            _io.emit(result)
            sys.exit(2 if result.get("infra_blocked") else 1)
        if args.run and result.get("goal"):
            store = KapiStore(db)
            failures = 0

            def _on_fail(r: dict) -> None:
                nonlocal failures
                failures += 1

            ticks = _daemon.run_daemon(store, goal_id=result["goal"]["goal_id"], max_ticks=1, poll_sec=0.1, use_worktree=True, on_failure=_on_fail)
            result["daemon_ticks"] = ticks
            result["daemon_failures"] = failures
            if failures:
                result["ok"] = False
                _io.emit(result)
                sys.exit(1)
        _io.emit(result)
    except ConflictError as exc:
        _io.emit_error("conflict", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("goal_from_spec_failed", str(exc), exit_code=1)


def cmd_goal_start(args):
    try:
        if not args.start_key.strip():
            raise ValueError("nonempty --start-key required")
        goal = _store_from_args(args).start(args.goal_id, args.plan_digest, args.start_key, _resolved_caller(args))
        _io.emit({"ok": True, "goal": goal})
    except Exception as exc:
        _io.emit_error("goal_start_failed", str(exc), exit_code=1)


def cmd_goal_list(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    _io.emit({"ok": True, "goals": store.list_goals(phase=args.phase)})


def cmd_goal_show(args: argparse.Namespace) -> None:
    if getattr(args, "node", None):
        from . import remote_node as _remote_node

        try:
            nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
            cfg = _remote_node.resolve_node_spec(args.node, nodes_path=nodes_path)
            tx = _remote_node.make_transport(cfg)
            res = tx.status(args.goal_id)
            out = {"ok": True, "node": cfg.name, "transport": cfg.transport, **res}
            _io.emit(out)
        except NotFoundError as exc:
            _io.emit_error("not_found", str(exc), exit_code=1)
        except _remote_node.RemoteNodeError as exc:
            _io.emit_error(exc.code, str(exc), exit_code=1)
        except Exception as exc:
            _io.emit_error("goal_show_failed", str(exc), exit_code=1)
        return
    try:
        store = _store_from_args(args)
        if getattr(args, "brief", False):
            from . import host_driver as _hd

            goal = store.get_goal(args.goal_id)
            tasks = store.list_tasks(args.goal_id)
            t_counts: dict[str, int] = {}
            for t in tasks:
                st = str(t.get("status") or "unknown")
                t_counts[st] = t_counts.get(st, 0) + 1
            open_advs = store.list_advisories(args.goal_id, open_only=True)
            ready = _hd.list_ready_tasks(store, args.goal_id)
            rem = ready.get("remediation_guidance")
            next_act = (
                "run_final" if ready.get("ready_for_final") else (
                    "remediate" if rem else (
                        "work_tasks" if ready.get("selectable_tasks") else goal["phase"]
                    )
                )
            )
            _io.emit({
                "ok": True,
                "goal_id": args.goal_id,
                "title": goal.get("title"),
                "phase": goal["phase"],
                "blocked_code": goal.get("blocked_code"),
                "revision": goal["revision"],
                "tasks": t_counts,
                "unread_advisories": open_advs,
                "next_action": next_act,
                **({"finalize_command": ready["finalize_command"]} if ready.get("finalize_command") else {}),
                **({"remediation_guidance": rem} if rem else {}),
            })
            return
        data = _digest.build_digest_data(store, args.goal_id)
        store.viewed(args.goal_id, "show")
        _io.emit({"ok": True, **data})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_goal_fetch(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        root = _resolve_repo_root(args.repo)
        nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
        cfg = _remote_node.resolve_node_spec(args.node, nodes_path=nodes_path)
        res = _remote_node.fetch_goal_from_node(node=cfg, remote_goal_id=args.goal_id, local_repo=root)
        _io.emit(res)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("goal_fetch_failed", str(exc), exit_code=1)


def cmd_goal_remote_list(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        receipts_path = Path(args.receipts_file).expanduser() if getattr(args, "receipts_file", None) else None
        receipts = _remote_node.list_remote_receipts(path=receipts_path)
        _io.emit({"ok": True, "receipts": receipts})
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("goal_remote_list_failed", str(exc), exit_code=1)


def cmd_goal_challenge(args: argparse.Namespace) -> None:
    try:
        path = _resolve_db_path(args)
        if not path.is_file():
            raise ValueError("challenge_missing_goal_db")
        result = challenge.compare(
            _store_from_args(args), goal_id=args.goal_id, candidate=args.candidate,
            suite=args.suite, change=args.change, expect_digest=args.expect_digest,
            include_paths=args.include_path, repeat=args.repeat,
        )
    except Exception as exc:
        result = {"ok": False, "comparable": False, "error": "challenge_failed", "message": str(exc)}
    _io.emit(result)
    if not result["ok"]:
        sys.exit(1)


def cmd_goal_add_task(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        task_gen = getattr(args, "generator", None)
        task_gen_hash = None
        goal = store.get_goal(args.goal_id)
        if task_gen:
            profiles = _router.load_goal_profiles(goal["repo_root"])
            binding = host.validate_task_profile(goal, task_gen, profiles)
            task_gen = binding["name"]
            task_gen_hash = binding["fingerprint"]
        task = store.add_task(
            args.goal_id,
            subject=args.subject,
            description=args.description,
            kind=args.kind,
            depends_on=args.depends_on,
            priority=args.priority,
            task_key=args.task_key, optional=args.optional, scenario_ids=args.scenario,
            write_scopes=args.write_scope,
            generator_profile=task_gen,
            generator_profile_hash=task_gen_hash,
        )
        out: dict = {"ok": True, "task": task}
        contract = goal.get("contract") or {}
        if contract and contract.get("coverage_mode", "strict_v2") == "strict_v2" and args.kind == "code" and not args.scenario:
            out["warning"] = (
                "zero_scenario_task_in_strict_v2_goal: attach at least one --scenario "
                "(or ensure your Oracle passes empty stage scenario_ids, or use `kapi goal from-spec` command_gate)"
            )
        _io.emit(out)
    except Exception as exc:
        _io.emit_error("add_task_failed", str(exc), exit_code=1)


def cmd_goal_amend_task(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = store.amend_task(
            args.goal_id,
            args.task_id,
            expected_revision=args.revision,
            description=args.description,
            append_note=args.append_note,
            retry_failed=bool(args.retry_failed),
            host=_resolved_caller(args),
        )
        _io.emit({"ok": True, **res})
    except Exception as exc:
        _io.emit_error("amend_task_failed", str(exc), exit_code=1)


def cmd_goal_pause(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        g = store.get_goal(args.goal_id)
        if _resolved_caller(args) != "cli" and args.revision is None:
            raise ConflictError("host changes require --revision from goal show")
        updated = store.update_goal_phase(
            args.goal_id,
            expected_revision=args.revision if args.revision is not None else g["revision"],
            phase="paused",
            blocked_code="manual_pause",
            blocked_message=args.reason,
        )
        gc_res = None
        try:
            from . import gc as _gc

            gc_res = _gc.retire_goal_resources(store, args.goal_id, reason="goal_paused", include_paused_terminal=True)
        except Exception:
            pass
        _io.emit({"ok": True, "goal": updated, "retired_resources": gc_res})
    except (NotFoundError, ConflictError) as exc:
        _io.emit_error("goal_pause_failed", str(exc), exit_code=1)


def cmd_goal_resume(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        g = store.get_goal(args.goal_id)
        if _resolved_caller(args) != "cli" and args.revision is None:
            raise ConflictError("host changes require --revision from goal show")
        updated = store.update_goal_phase(
            args.goal_id,
            expected_revision=args.revision if args.revision is not None else g["revision"],
            phase="active",
            add_max_rounds=args.add_rounds,
            retry_failed_tasks=args.retry_failed,
            add_total_budget_usd=args.add_budget_usd,
            add_daily_budget_usd=args.add_daily_budget_usd,
            budget_policy=getattr(args, "budget_policy", None),
        )
        _io.emit({"ok": True, "goal": updated})
    except (NotFoundError, ConflictError, ValueError) as exc:
        _io.emit_error("goal_resume_failed", str(exc), exit_code=1)


def cmd_goal_approve(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = store.decide_approval(
            args.approval_id,
            decision=args.decision,
            note=args.note,
            resume_goal=args.resume_goal,
            add_total_budget_usd=args.add_budget_usd,
            add_daily_budget_usd=args.add_daily_budget_usd,
            add_max_rounds=args.add_rounds,
            retry_failed_tasks=args.retry_failed,
            switch_generator=getattr(args, "switch_generator", None),
        )
        gate_info = None
        proj_store = KapiStore(store.db_path)
        if proj_store.get_orca_gate(args.approval_id) is not None:
            from . import orca_worker

            try:
                gate_info = orca_worker.resolve_mirrored_gate(proj_store, args.approval_id)
            except Exception as gate_exc:
                gate_info = {
                    "resolved": False,
                    "delivery_state": "answered_not_delivered",
                    "reconcile_hint": f"kapi goal orca sync-gates --goal-id {res.get('goal_id', '')}",
                    "error": str(gate_exc),
                }
        out = {"ok": True, "approval": res}
        if gate_info is not None:
            out["orca_gate"] = gate_info
        _io.emit(out)
    except Exception as exc:
        _io.emit_error("approval_failed", str(exc), exit_code=1)


def cmd_goal_attach(args: argparse.Namespace) -> None:
    try:
        from . import orca_worker

        store = _store_from_args(args)
        handle = args.orca_handle or os.environ.get("ORCA_TERMINAL_HANDLE", "")
        result = orca_worker.attach_goal(store, args.goal_id, coordinator_handle=handle, run_id=args.run_id, resume=not args.no_resume)
        _io.emit(result)
    except Exception as exc:
        _io.emit_error("goal_attach_failed", str(exc), exit_code=1)


def cmd_goal_orca(args: argparse.Namespace) -> None:
    try:
        from . import orca_worker

        if args.orca_cmd == "bot-setup":
            import shlex

            bname = str(getattr(args, "name", "kapi-advisor") or "kapi-advisor")
            bagent = str(getattr(args, "agent", "codex") or "codex")
            locked_db = str(getattr(args, "db", "") or "").strip()
            mcp_parts = ["kapi", "mcp", "--advisor", "--advisor-source", shlex.quote(bname)]
            if locked_db:
                mcp_parts += ["--db", shlex.quote(locked_db)]
            mcp_cmd = " ".join(mcp_parts)
            step1_cmd = (
                f"orca bot create --offer --name {shlex.quote(bname)} --agent {shlex.quote(bagent)} "
                f"--purpose {shlex.quote('Watch active Kapi goals for Layer-5 goal drift and surface graded non-blocking advice')} "
                f"--watches {shlex.quote(f'Kapi goals, final reviews, and workspace blockers via {mcp_cmd}')} "
                f"--does {shlex.quote('Record evidence-backed advisories via kapi_goal_advise without hijacking main sessions')} "
                f"--reports {shlex.quote('Use orca bot reply --react 👍 + NO_REPLY for quiet acks, --note path:line:text on PRs, and orca bot post --to owner only for warning/critical alerts')}"
            )
            step2_cmd = "orca bot list --json"
            step3_cmd = f"orca bot tools add {shlex.quote(mcp_cmd)} --name kapi-advisor --bot {shlex.quote(bname)}"
            step4_cmd = f"orca bot tools --bot {shlex.quote(bname)} --json"
            _io.emit({
                "ok": True,
                "bot_name": bname,
                "mcp_command": mcp_cmd,
                "readonly_mcp_command": "kapi mcp --readonly",
                "requires_human_confirmation_between_steps": True,
                "steps": [
                    {"stage": 1, "id": "propose_bot", "wait_for_human_accept": True, "command": step1_cmd},
                    {"stage": 2, "id": "confirm_bot_identity", "note": "Verify final bot name in case owner edited the offer card before attaching tools.", "command": step2_cmd},
                    {"stage": 3, "id": "attach_mcp_tool", "command": step3_cmd},
                    {"stage": 4, "id": "verify_tools", "command": step4_cmd},
                ],
                "commands": [step1_cmd, step2_cmd, step3_cmd, step4_cmd],
                "security_policy": (
                    "Privilege separation: `--advisor` grants read + source-pinned advisory writes only (kapi_task_submit and human approvals forbidden); "
                    "use `kapi mcp --readonly` when zero SQLite writes are desired."
                ),
            })
            return
        store = _store_from_args(args)
        if args.orca_cmd == "status":
            store.get_goal(args.goal_id)
            _io.emit(
                {
                    "ok": True,
                    "goal_id": args.goal_id,
                    "binding": store.get_orca_binding(args.goal_id),
                    "dispatches": store.list_external_dispatches(args.goal_id),
                    "gates": store.list_orca_gates(args.goal_id),
                }
            )
        elif args.orca_cmd == "sync-gates":
            repaired = orca_worker.reconcile_mirrored_gates(store, args.goal_id)
            gates = orca_worker.sync_approvals_to_gates(store, args.goal_id, reconcile_first=False)
            _io.emit({"ok": True, "goal_id": args.goal_id, "gates": gates, "repaired_gates": repaired})
        elif args.orca_cmd == "abandon":
            res = orca_worker.abandon_orca_attempt(store, args.goal_id, args.attempt_id)
            _io.emit({"ok": True, **res})
        elif args.orca_cmd == "deny":
            res = orca_worker.soft_deny_orca_attempt(
                store,
                args.goal_id,
                args.attempt_id,
                prompt_id=args.prompt_id,
                reason=args.reason,
            )
            _io.emit(res)
        elif args.orca_cmd == "send":
            res = orca_worker.send_structured_message(
                store,
                args.goal_id,
                to=args.to,
                subject=args.subject,
                msg_type=args.msg_type,
                contract_ref=args.contract_ref,
                commit_sha=args.commit_sha,
                evidence_path=args.evidence_path,
                blocker=args.blocker,
            )
            _io.emit(res)
        elif args.orca_cmd == "poll":
            types = [t.strip() for t in (args.types or "").split(",") if t.strip()] or None
            res = orca_worker.poll_structured_messages(store, args.goal_id, peek=not args.consume, types=types)
            _io.emit(res)
        elif args.orca_cmd == "reply":
            res = orca_worker.reply_structured_message(
                store,
                args.goal_id,
                message_id=args.message_id,
                contract_ref=args.contract_ref,
                commit_sha=args.commit_sha,
                evidence_path=args.evidence_path,
                blocker=args.blocker,
            )
            _io.emit(res)
    except Exception as exc:
        _io.emit_error("goal_orca_failed", str(exc), exit_code=1)


def cmd_goal_digest(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        store.get_goal(args.goal_id)
        store.viewed(args.goal_id, "digest")
        if args.format == "markdown":
            print(_digest.render_digest_markdown(store, args.goal_id))
        elif getattr(args, "since", None):
            _io.emit(_digest.build_incremental_digest(store, args.goal_id, since=args.since))
        else:
            _io.emit({"ok": True, **_digest.build_incremental_digest(store, args.goal_id)})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_goal_advise_add(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        rec = store.add_advisory(
            args.goal_id,
            severity=args.severity,
            message=args.message,
            evidence_ref=args.evidence_ref,
            source=args.source,
        )
        _io.emit({"ok": True, "advisory": rec})
    except (NotFoundError, ValueError) as exc:
        _io.emit_error("advise_add_failed", str(exc), exit_code=1)


def cmd_goal_advise_list(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        store.get_goal(args.goal_id)
        items = store.list_advisories(args.goal_id, open_only=not getattr(args, "include_all", False))
        _io.emit({"ok": True, "goal_id": args.goal_id, "advisories": items})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_goal_advise_ack(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        rec = store.ack_advisory(
            args.goal_id,
            args.advisory_id,
            disposition=args.disposition,
            note=args.note,
        )
        _io.emit({"ok": True, "advisory": rec})
    except (NotFoundError, KeyError, ValueError) as exc:
        _io.emit_error("advise_ack_failed", str(exc), exit_code=1)


def cmd_goal_constrain_add(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        rec = store.add_constraint(
            args.goal_id,
            body=args.body,
            invalidation_condition=getattr(args, "invalidation_condition", "") or "",
            supersedes_id=getattr(args, "supersedes_id", "") or "",
        )
        _io.emit({"ok": True, "constraint": rec})
    except (NotFoundError, ConflictError, KeyError, ValueError) as exc:
        _io.emit_error("constrain_add_failed", str(exc), exit_code=1)


def cmd_goal_constrain_close(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        rec = store.close_constraint(args.goal_id, args.constraint_id, reason=args.reason)
        _io.emit({"ok": True, "constraint": rec})
    except (NotFoundError, ConflictError, KeyError, ValueError) as exc:
        _io.emit_error("constrain_close_failed", str(exc), exit_code=1)


def cmd_goal_constrain_list(args: argparse.Namespace) -> None:
    from . import constraints as _constraints

    try:
        store = _store_from_args(args)
        items = store.list_constraints(args.goal_id, active_only=not getattr(args, "include_all", False))
        with store._ro() as conn:
            rendered = _constraints.render_constraints_tail(conn, args.goal_id)
        _io.emit({"ok": True, "goal_id": args.goal_id, "constraints": items, "tail": rendered})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_bench_run(args: argparse.Namespace) -> None:
    from . import bench as _bench

    res = _bench.run_benchmark_slice()
    _io.emit(res)
    if not res.get("passed"):
        sys.exit(1)


def cmd_bench_verify(args: argparse.Namespace) -> None:
    from . import bench_verify as _bench_verify

    res = _bench_verify.run_verify_benchmark()
    _io.emit(res)
    if not res.get("passed"):
        sys.exit(1)


def cmd_goal_dashboard(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    server = _digest.make_dashboard_server(store, host=args.host, port=args.port)
    _io.warn(f"Kapi {__version__} Mission Control listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def cmd_daemon_run(args: argparse.Namespace) -> None:
    from . import always_on as _always_on
    from . import notifications as _notifications

    # A service may run forever. Send a safe signal immediately and keep
    # the count independent of the scheduler's bounded recent-results list.
    failures = 0
    quiet = bool(getattr(args, "quiet", False))

    def on_failure(result: dict) -> None:
        nonlocal failures
        failures += 1
        _io.warn(f"daemon {result['action']} goal={result['goal_id']!r}")

    def on_progress(result: dict) -> None:
        if not quiet:
            _io.warn(_always_on.format_progress_line(result))

    try:
        store = _store_from_args(args)
        explicit_exit_on_block = bool(getattr(args, "exit_on_block", False))
        keep_waiting = bool(getattr(args, "keep_waiting", False))
        if explicit_exit_on_block and keep_waiting:
            _io.emit_error("invalid_arguments", "--exit-on-block and --keep-waiting cannot be combined", exit_code=2)
            return
        exit_on_block = explicit_exit_on_block or (
            bool(args.goal_id) and not keep_waiting and not args.once and args.max_ticks is None
        )
        use_sync = bool(getattr(args, "sync", False))
        max_goal_workers = max(1, int(getattr(args, "max_goal_workers", 4) or 4))
        use_async = (not args.once) and (args.max_ticks != 1) and (not use_sync)
        notify_cfg = None
        try:
            env_cfg_path = (os.environ.get("KAPI_NOTIFY_CONFIG") or "").strip()
            notify_cfg = _notifications.load_notify_config(Path(env_cfg_path) if env_cfg_path else None)
        except Exception:
            notify_cfg = None
        use_lock = (not args.once and args.max_ticks is None and not bool(getattr(args, "no_lock", False)))

        def _execute_loop(eff_max_ticks: int | None) -> list[dict]:
            if use_async:
                from . import scheduler as _scheduler

                sched_res = _scheduler.run_async_scheduler_loop(
                    store,
                    goal_id=args.goal_id,
                    max_goal_workers=max_goal_workers,
                    poll_sec=args.poll_sec,
                    max_ticks=eff_max_ticks,
                    exit_on_block=exit_on_block,
                    notify_config=notify_cfg,
                    on_progress=on_progress,
                    on_failure=on_failure,
                )
                return list(sched_res.get("results") or [])
            return _daemon.run_daemon(
                store,
                goal_id=args.goal_id,
                max_ticks=eff_max_ticks,
                poll_sec=args.poll_sec,
                use_worktree=True,
                on_failure=on_failure,
                on_progress=on_progress,
                notify_config=notify_cfg,
                exit_on_block=exit_on_block,
            )

        if use_lock:
            with (_always_on.DaemonLock(store.db_path), _always_on.SchedulerHeartbeat(store, mode="daemon", poll_sec=args.poll_sec)):
                results = _execute_loop(None)
        else:
            results = _execute_loop(1 if args.once else args.max_ticks)
    except _always_on.DaemonAlreadyRunningError as exc:
        _io.emit_error("daemon_already_running", str(exc), exit_code=1)
        return
    except Exception as exc:
        _io.emit_error("daemon_failed", type(exc).__name__, exit_code=1)
        return
    if exit_on_block and args.goal_id:
        try:
            cur = store.get_goal(args.goal_id)
        except NotFoundError:
            cur = None
        last_tick_block = results[-1] if (results and results[-1].get("action") in _daemon._TERMINAL_TICK_BLOCK_ACTIONS) else None
        if (cur is not None and cur["phase"] in ("needs_human", "paused", "paused_budget", "blocked") and not cur.get("wake_at")):
            _io.emit({
                "ok": False,
                "exit_reason": "blocked",
                "goal_id": args.goal_id,
                "phase": cur["phase"],
                "blocked_code": cur.get("blocked_code"),
                "blocked_message": cur.get("blocked_message"),
                "pending_approvals": store.list_approvals(args.goal_id, status="pending"),
                "failure_count": failures,
                "ticks": results,
            })
            raise SystemExit(3)
        if last_tick_block is not None:
            bcode = str(last_tick_block.get("error") or last_tick_block.get("reason") or last_tick_block.get("action"))
            _io.emit({
                "ok": False,
                "exit_reason": "blocked",
                "goal_id": args.goal_id,
                "phase": cur["phase"] if cur is not None else "unknown",
                "blocked_code": bcode,
                "blocked_message": bcode,
                "pending_approvals": store.list_approvals(args.goal_id, status="pending") if cur is not None else [],
                "failure_count": failures,
                "ticks": results,
            })
            raise SystemExit(3)
    if failures:
        _io.emit({"ok": False, "failure_count": failures, "ticks": results})
        raise SystemExit(1)
    _io.emit({"ok": True, "ticks": results})


def cmd_daemon_reconcile(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = _daemon.reconcile_goal(store, args.goal_id)
        _io.emit({"ok": True, **res})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_oracle_verify(args: argparse.Namespace) -> None:
    rec = _oracle.run_oracle(
        worktree=Path(args.worktree),
        oracle_cmd=args.oracle_cmd,
        base_commit=args.base_commit,
        holdout_dir=args.holdout_dir,
        timeout_sec=args.timeout_sec,
    )
    _io.emit({"ok": rec.passed, "receipt": rec.to_dict()})
    if not rec.passed:
        sys.exit(1)


def cmd_ledger_show(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        _io.emit({"ok": True, "snapshot": store.get_budget_snapshot(args.goal_id).to_dict(), "entries": store.list_ledger(args.goal_id)})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_registry_list(args: argparse.Namespace) -> None:
    reg = _registry_from_args(args)
    tools = reg.list_all() if args.all else reg.list_qualified()
    _io.emit({"ok": True, "tools": tools})


def cmd_registry_register(args: argparse.Namespace) -> None:
    try:
        reg = _registry_from_args(args)
        entry = reg.register_candidate(name=args.name, script_path=Path(args.script), test_cmd=args.test_cmd, description=args.description)
        _io.emit({"ok": True, "tool": entry})
    except Exception as exc:
        _io.emit_error("registry_register_failed", str(exc), exit_code=1)


def cmd_registry_qualify(args: argparse.Namespace) -> None:
    try:
        reg = _registry_from_args(args)
        entry = reg.qualify(args.name, test_cmd=args.test_cmd)
        ok = entry["status"] == "qualified"
        _io.emit({"ok": ok, "tool": entry})
        if not ok:
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("registry_qualify_failed", str(exc), exit_code=1)


def cmd_router_list(args: argparse.Namespace) -> None:
    profiles = _router.load_profiles()
    items = []
    for name in sorted(profiles):
        p = profiles[name]
        status = _router.check_profile_readiness(p)
        items.append({**host.binding(p), **status, "vendor": p.vendor, "tier": p.tier, "model": p.model})
    _io.emit({"ok": True, "profiles": items})


def cmd_router_probe(args: argparse.Namespace) -> None:
    from . import providers as _providers

    try:
        if getattr(args, "provider", None):
            w = _providers.get_native_worker(args.provider)
            _io.emit({"ok": True, "provider": w.name, "snapshot": w.probe().to_dict()})
        else:
            _io.emit({"ok": True, "providers": _providers.probe_all_providers()})
    except KeyError as exc:
        _io.emit_error("unknown_provider", str(exc), exit_code=1)


def cmd_workspace_init(args: argparse.Namespace) -> None:
    from . import workspace as _workspace

    try:
        res = _workspace.init_workspace(Path(args.ws_dir), name=args.name, force=bool(args.force))
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("workspace_init_failed", str(exc), exit_code=1)


def cmd_workspace_status(args: argparse.Namespace) -> None:
    from . import workspace as _workspace

    try:
        res = _workspace.workspace_status(Path(args.ws_dir), db_path=Path(args.ws_db) if args.ws_db else None)
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("workspace_status_failed", str(exc), exit_code=1)


def cmd_workspace_goal(args: argparse.Namespace) -> None:
    from . import workspace as _workspace

    try:
        res = _workspace.launch_workspace_goal(
            Path(args.ws_dir),
            change=args.change,
            yes=bool(args.yes),
            generator=args.generator,
            verifier=args.verifier,
            execution_runtime=args.execution_runtime,
            budget_policy=args.budget_policy,
            total_budget_usd=args.total_budget_usd,
            daily_budget_usd=args.daily_budget_usd,
            db_path=Path(args.ws_db) if args.ws_db else None,
            caller_host=getattr(args, "caller", None),
            skip_preflight=bool(args.skip_preflight),
        )
        if not res.get("ok"):
            _io.emit(res)
            sys.exit(2 if res.get("infra_blocked") else 1)
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("workspace_goal_failed", str(exc), exit_code=1)


def cmd_workspace_verify(args: argparse.Namespace) -> None:
    from . import workspace as _workspace

    try:
        res = _workspace.verify_workspace(
            Path(args.ws_dir),
            ws_goal_id=args.ws_goal_id,
            verifier=args.verifier,
            generator=args.generator,
            timeout_sec=args.timeout_sec,
            db_path=Path(args.ws_db) if args.ws_db else None,
        )
        _io.emit(res)
        if not res.get("verified"):
            sys.exit(2 if res.get("infra_blocked") else 1)
    except Exception as exc:
        _io.emit_error("workspace_verify_failed", str(exc), exit_code=1)


def cmd_workspace_digest(args: argparse.Namespace) -> None:
    from . import workspace as _workspace

    try:
        res = _workspace.workspace_digest(Path(args.ws_dir), ws_goal_id=args.ws_goal_id, db_path=Path(args.ws_db) if args.ws_db else None)
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("workspace_digest_failed", str(exc), exit_code=1)


def _load_notify_cfg_from_args(args: argparse.Namespace):
    from . import notifications as _notifications

    raw_p = getattr(args, "notify_config", None) or (os.environ.get("KAPI_NOTIFY_CONFIG") or "").strip() or None
    return _notifications.load_notify_config(Path(raw_p).expanduser() if raw_p else None)


def cmd_serve(args: argparse.Namespace) -> None:
    from . import always_on as _always_on
    from . import control_plane as _control_plane

    try:
        store = _store_from_args(args)
        tok_path = Path(args.token_file).expanduser() if args.token_file else None
        token = (
            args.token.strip()
            if isinstance(args.token, str) and args.token.strip()
            else _control_plane.load_or_create_token(tok_path, create=bool(args.init_token))
        )
        notify_cfg = _load_notify_cfg_from_args(args)
        quiet = bool(getattr(args, "quiet", False))

        def _on_ready(h: str, p: int) -> None:
            fmt_host = f"[{h}]" if ":" in h and not h.startswith("[") else h
            _io.warn(f"Kapi {__version__} Always-On Control Plane listening on http://{fmt_host}:{p} (Bearer auth enabled)")

        def _on_prog(r: dict) -> None:
            if not quiet:
                _io.warn(_always_on.format_progress_line(r))

        _always_on.run_always_on_server(
            store,
            bind=args.bind,
            port=args.port,
            token=token,
            allow_unsafe_bind=bool(args.allow_unsafe_bind),
            max_remote_budget_bump_usd=float(args.max_budget_bump_usd),
            run_scheduler=not bool(args.no_daemon),
            goal_id=args.goal_id,
            poll_sec=float(args.poll_sec),
            max_goal_workers=max(1, int(getattr(args, "max_goal_workers", 4) or 4)),
            use_async_scheduler=not bool(getattr(args, "sync", False)),
            notify_config=notify_cfg,
            on_progress=_on_prog,
            on_ready=_on_ready,
        )
    except _always_on.DaemonAlreadyRunningError as exc:
        _io.emit_error("daemon_already_running", str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("serve_failed", str(exc), exit_code=1)


def cmd_notify_status(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        cfg = _load_notify_cfg_from_args(args)
        rows = store.list_notifications(goal_id=args.goal_id, status=args.status, limit=50)
        _io.emit({"ok": True, "config": cfg.redacted_summary(), "notifications": rows})
    except Exception as exc:
        _io.emit_error("notify_status_failed", str(exc), exit_code=1)


def cmd_notify_test(args: argparse.Namespace) -> None:
    from . import notifications as _notifications

    try:
        cfg = _load_notify_cfg_from_args(args)
        if not cfg.has_channels():
            _io.emit_error("notify_no_channels", "No notification channels configured in ~/.kapi/notify.toml or env", exit_code=1)
            return
        msg = {
            "outbox_id": "ntf-test",
            "event_kind": "kapi.test",
            "goal_id": "test",
            "approval_id": None,
            "phase": "active",
            "revision": 0,
            "subject": f"[Kapi {__version__}] Notification Test",
            "body": str(args.message),
            "priority": "default",
            "tags": "white_check_mark,kapi",
        }
        ok, results, err = _notifications.deliver_message(cfg, msg)
        _io.emit({"ok": ok, "results": results, "error": err or None})
        if not ok:
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("notify_test_failed", str(exc), exit_code=1)


def cmd_notify_drain(args: argparse.Namespace) -> None:
    from . import notifications as _notifications

    try:
        store = _store_from_args(args)
        cfg = _load_notify_cfg_from_args(args)
        res = _notifications.drain_outbox(store, cfg, limit=int(args.limit), selective=bool(getattr(cfg, "selective_interruption", True)))
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("notify_drain_failed", str(exc), exit_code=1)


def cmd_service_render(args: argparse.Namespace) -> None:
    from . import always_on as _always_on

    try:
        db = Path(args.db).expanduser() if args.db else None
        if args.target == "launchd":
            out = _always_on.render_launchd_plist(
                label=args.label,
                db_path=db,
                bind=args.bind,
                port=args.port,
                poll_sec=args.poll_sec,
                with_control_plane=not bool(args.no_control_plane),
            ).decode("utf-8")
        elif args.target == "systemd":
            out = _always_on.render_systemd_unit(
                label=args.label,
                db_path=db,
                bind=args.bind,
                port=args.port,
                poll_sec=args.poll_sec,
                with_control_plane=not bool(args.no_control_plane),
            )
        else:
            out = _always_on.render_docker_compose(label=args.label, bind=args.bind, port=args.port, poll_sec=args.poll_sec)
        sys.stdout.write(out)
    except Exception as exc:
        _io.emit_error("service_render_failed", str(exc), exit_code=1)


def cmd_service_install(args: argparse.Namespace) -> None:
    from . import always_on as _always_on

    try:
        db = Path(args.db).expanduser() if args.db else None
        tok = Path(args.token_file).expanduser() if args.token_file else None
        ncfg = Path(args.notify_config).expanduser() if args.notify_config else None
        res = _always_on.install_launchd_service(
            label=args.label,
            db_path=db,
            bind=args.bind,
            port=args.port,
            poll_sec=args.poll_sec,
            with_control_plane=not bool(args.no_control_plane),
            token_file=tok,
            notify_config_path=ncfg,
            load=not bool(args.no_load),
        )
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("service_install_failed", str(exc), exit_code=1)


def cmd_service_uninstall(args: argparse.Namespace) -> None:
    from . import always_on as _always_on

    try:
        _io.emit(_always_on.uninstall_launchd_service(label=args.label))
    except Exception as exc:
        _io.emit_error("service_uninstall_failed", str(exc), exit_code=1)


def cmd_service_status(args: argparse.Namespace) -> None:
    from . import always_on as _always_on

    try:
        _io.emit(_always_on.launchd_service_status(label=args.label))
    except Exception as exc:
        _io.emit_error("service_status_failed", str(exc), exit_code=1)


def cmd_task_next(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        _io.emit(_hd.list_ready_tasks(store, args.goal_id, max_count=args.max_count))
    except Exception as exc:
        _io.emit_error("task_next_failed", str(exc), exit_code=1)


def cmd_task_checkout(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        res = _hd.checkout_task(
            store,
            args.goal_id,
            task_id=args.task_id,
            caller_host=_resolved_caller(args),
            worker_profile=args.worker_profile,
            lease_sec=float(args.lease_sec),
        )
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("task_checkout_failed", str(exc), exit_code=1)


def cmd_task_heartbeat(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        res = _hd.heartbeat_attempt(store, args.goal_id, args.attempt_id, args.lease_token, lease_sec=float(args.lease_sec))
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("task_heartbeat_failed", str(exc), exit_code=1)


def cmd_task_submit(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        notify_cfg = None
        try:
            notify_cfg = _load_notify_cfg_from_args(args)
        except Exception:
            notify_cfg = None
        res = _hd.submit_attempt(
            store,
            args.goal_id,
            args.attempt_id,
            args.lease_token,
            notify_config=notify_cfg,
            input_tokens=getattr(args, "input_tokens", None),
            output_tokens=getattr(args, "output_tokens", None),
            actual_usd=getattr(args, "actual_usd", None),
        )
        if res.get("ok") and getattr(args, "auto_finalize", False) and res.get("ready_for_final"):
            res["final_result"] = _hd.finalize_goal(store, args.goal_id)
            if not res["final_result"].get("ok"):
                res["ok"] = False
                res["remediation_guidance"] = res["final_result"].get("remediation_guidance")
        _io.emit(res)
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("task_submit_failed", str(exc), exit_code=1)


def cmd_task_finalize(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        res = _hd.finalize_goal(store, args.goal_id)
        _io.emit(res)
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("task_finalize_failed", str(exc), exit_code=1)


def cmd_task_abort(args: argparse.Namespace) -> None:
    from . import host_driver as _hd

    try:
        store = _store_from_args(args)
        res = _hd.abort_attempt(store, args.goal_id, args.attempt_id, args.lease_token, reason=args.reason)
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("task_abort_failed", str(exc), exit_code=1)


def cmd_task_add_remediation(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = store.add_remediation_tasks(
            args.goal_id,
            source_attempt_id=args.source_attempt_id,
            tasks=[{
                "subject": args.subject,
                "description": args.description,
                "kind": "code",
                "write_scopes": args.write_scope,
                "scenario_ids": list(args.scenario or []),
            }],
            expected_revision=args.revision,
            max_remediations=int(args.max_remediations),
            idempotency_key=args.request_id,
        )
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("task_add_remediation_failed", str(exc), exit_code=1)


def cmd_gate(args: argparse.Namespace) -> None:
    from . import gate as _gate
    from . import gate_format as _gate_format

    try:
        eff_review = str(args.review_engine or "off")
        raw_panel = getattr(args, "panel_mode", None)
        eff_panel = str(raw_panel) if raw_panel is not None else ("auto" if eff_review != "off" else "off")
        res = _gate.run_gate(
            args.repo,
            base_ref=args.base_ref,
            verify_config_rel=args.verify_config,
            test_cmd=args.test_cmd,
            auto_deps=bool(args.auto_deps),
            review_engine=eff_review,
            review_model=getattr(args, "review_model", None),
            panel_mode=eff_panel,
            author_vendor=args.author_vendor,
            protected_paths=list(args.protected_path or []),
            allow_kapi_source_edits=bool(args.allow_kapi_source_edits),
            review_effort=str(getattr(args, "review_effort", "auto") or "auto"),
            deep_review=bool(getattr(args, "deep_review", False)),
            auto_changed_tests=not bool(getattr(args, "no_auto_changed_tests", False)),
            intent_text=getattr(args, "intent_text", None),
            intent_file=getattr(args, "intent_file", None),
            spec_change=getattr(args, "spec_change", None),
            focus_text=getattr(args, "focus_text", None),
            focus_file=getattr(args, "focus_file", None),
            empirical=bool(getattr(args, "empirical", False)),
            preflight=bool(getattr(args, "preflight", False)),
            review_only=bool(getattr(args, "review_only", False)),
            parallel_review=not bool(getattr(args, "sequential_review", False)),
            secret_scan=not bool(getattr(args, "no_secret_scan", False)),
            mutate_mode=str(getattr(args, "mutate_mode", "off") or "off"),
            mutant_budget=int(getattr(args, "mutant_budget", 12) or 12),
            allow_unreviewed=bool(getattr(args, "allow_unreviewed", False)),
        )
        if str(getattr(args, "output_format", "json") or "json") == "markdown":
            print(_gate_format.format_gate_markdown(res), end="")
        else:
            _io.emit(res)
        if not res.get("passed"):
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("gate_failed", str(exc), exit_code=1)


def cmd_converge(args: argparse.Namespace) -> None:
    from . import convergence as _convergence
    from . import gate_format as _gate_format

    try:
        raw_max_rounds = getattr(args, "max_rounds", None)
        eff_review = str(args.review_engine or "off")
        raw_panel = getattr(args, "panel_mode", None)
        eff_panel = str(raw_panel) if raw_panel is not None else ("auto" if eff_review != "off" else "off")
        res = _convergence.run_convergence(
            args.repo,
            fixer=getattr(args, "fixer", None),
            fixer_cmd=getattr(args, "fixer_cmd", None),
            max_rounds=2 if raw_max_rounds is None else int(raw_max_rounds),
            base_ref=args.base_ref,
            verify_config_rel=args.verify_config,
            test_cmd=args.test_cmd,
            auto_deps=bool(args.auto_deps),
            review_engine=eff_review,
            panel_mode=eff_panel,
            author_vendor=args.author_vendor,
            protected_paths=list(args.protected_path or []),
            allow_kapi_source_edits=bool(args.allow_kapi_source_edits),
            review_effort=str(getattr(args, "review_effort", "auto") or "auto"),
            deep_review=bool(getattr(args, "deep_review", False)),
            empirical=bool(getattr(args, "empirical", False)),
            intent_text=getattr(args, "intent_text", None),
            intent_file=getattr(args, "intent_file", None),
            spec_change=getattr(args, "spec_change", None),
            focus_text=getattr(args, "focus_text", None),
            focus_file=getattr(args, "focus_file", None),
            parallel_review=not bool(getattr(args, "sequential_review", False)),
            keep_worktree=bool(getattr(args, "keep_worktree", False)),
        )
        if str(getattr(args, "output_format", "json") or "json") == "markdown":
            print(_gate_format.format_converge_markdown(res), end="")
        else:
            _io.emit(res)
        if not res.get("converged"):
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("converge_failed", str(exc), exit_code=1)


def cmd_gc(args: argparse.Namespace) -> None:
    from . import gc as _gc

    try:
        res = _gc.run_gc(
            apply=bool(args.apply),
            include_paused=bool(args.include_paused),
            include_stale_active=bool(args.include_stale_active),
            include_orphans=bool(args.include_orphans),
            include_tmp_dbs=bool(args.include_tmp_dbs),
            older_than_hours=float(args.older_than_hours),
            stale_lease_hours=float(args.stale_lease_hours),
        )
        _io.emit(res)
    except Exception as exc:
        _io.emit_error("gc_failed", str(exc), exit_code=1)


# ============================================================
# Cross-Node Remote Registry & Destination Handlers (v1.4.0)
# ============================================================


def _nodes_path_from_args(args: argparse.Namespace) -> Path | None:
    raw = getattr(args, "nodes_file", None)
    return Path(raw).expanduser() if raw else None


def cmd_node_add(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        cfg = _remote_node.NodeConfig(
            name=args.name,
            transport=args.transport,
            orca_environment=args.orca_env or "",
            ssh_target=args.ssh or "",
            remote_repo_root=args.remote_repo or "",
            remote_runtime=args.remote_runtime or "local",
            control_plane_url=args.control_plane_url or "",
            token_env=args.token_env or "",
            default_generator=args.generator or "",
            default_verifier=args.verifier or "",
            db_path=args.db_path or "",
            allow_unsafe_host=bool(getattr(args, "allow_unsafe_host", False)),
        )
        saved = _remote_node.save_node(cfg, path=_nodes_path_from_args(args))
        _io.emit({"ok": True, "node": cfg.to_dict(), "nodes_file": str(saved)})
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("node_add_failed", str(exc), exit_code=1)


def cmd_node_list(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        nodes = _remote_node.load_nodes(path=_nodes_path_from_args(args))
        _io.emit({"ok": True, "nodes": [nodes[name].to_dict() for name in sorted(nodes)]})
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("node_list_failed", str(exc), exit_code=1)


def cmd_node_probe(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        cfg = _remote_node.resolve_node_spec(
            args.name,
            nodes_path=_nodes_path_from_args(args),
            remote_repo_root=args.remote_repo or "",
            remote_runtime=args.remote_runtime,
        )
        repo_ctx: dict[str, object] = {
            "repo_root": args.remote_repo or cfg.remote_repo_root or "",
            "remote_runtime": args.remote_runtime or cfg.remote_runtime or "local",
        }
        local_root = _resolve_repo_root(args.repo)
        try:
            repo_key = _remote_node.compute_repo_canonical_key(local_root)
            base_sha = _remote_node.resolve_head_sha(local_root)
            repo_ctx["repo_canonical_key"] = repo_key
            repo_ctx["expected_repo_key"] = repo_key
            repo_ctx["base_sha"] = base_sha
            repo_ctx["expected_base_sha"] = base_sha
        except _remote_node.RemoteNodeError:
            pass
        eff_gen = args.generator or cfg.default_generator
        eff_ver = args.verifier or cfg.default_verifier
        if eff_gen:
            repo_ctx["generator"] = eff_gen
        if eff_ver:
            repo_ctx["verifier"] = eff_ver

        tx = _remote_node.make_transport(cfg)
        res = tx.probe(repo_ctx)
        out = {"node": cfg.name, "transport": cfg.transport, **res}
        _io.emit(out)
        if "ready" in res:
            is_ready = bool(res.get("ready"))
        else:
            sched = res.get("scheduler") if isinstance(res.get("scheduler"), dict) else {}
            is_ready = bool(res.get("ok")) and bool(sched.get("alive", True))
        if not is_ready:
            sys.exit(1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("node_probe_failed", str(exc), exit_code=1)


def cmd_node_rm(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        removed = _remote_node.remove_node(args.name, path=_nodes_path_from_args(args))
        _io.emit({"ok": True, "name": args.name, "removed": removed})
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("node_rm_failed", str(exc), exit_code=1)


def _read_json_input(
    *,
    payload_file: str | None = None,
    read_stdin: bool = False,
    required: bool = False,
) -> dict:
    raw = ""
    if payload_file and payload_file != "-":
        raw = Path(payload_file).expanduser().read_text(encoding="utf-8")
    elif payload_file == "-" or read_stdin:
        raw = sys.stdin.read()
    elif required and not sys.stdin.isatty():
        raw = sys.stdin.read()

    if not raw.strip():
        if required:
            raise ValueError("Empty JSON payload input")
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("JSON payload must be an object")
    return parsed


def cmd_remote_probe(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        req = _read_json_input(read_stdin=bool(getattr(args, "json_stdin", False)) or (args.repo is None and not sys.stdin.isatty()), required=False)
        repo_raw = args.repo or str(req.get("repo_root") or "").strip() or "."
        repo_root = Path(repo_raw).expanduser().resolve()
        db = _resolve_db_path(args, repo_root)
        expected_repo_key = args.expected_repo_key or req.get("expected_repo_key") or req.get("repo_canonical_key")
        expected_base_sha = args.expected_base_sha or req.get("expected_base_sha") or req.get("base_sha")
        generator = args.generator or req.get("generator")
        verifier = args.verifier or req.get("verifier")
        remote_runtime = args.remote_runtime or str(req.get("remote_runtime") or "local").strip() or "local"

        res = _remote_node.remote_probe(
            store=KapiStore(db),
            repo_root=repo_root,
            expected_repo_key=str(expected_repo_key) if expected_repo_key else None,
            expected_base_sha=str(expected_base_sha) if expected_base_sha else None,
            generator=str(generator) if generator else None,
            verifier=str(verifier) if verifier else None,
            remote_runtime=remote_runtime,
            require_scheduler=not bool(args.no_require_scheduler),
        )
        _io.emit(res)
        if not res.get("ready"):
            sys.exit(1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("remote_probe_failed", str(exc), exit_code=1)


def cmd_remote_accept(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        payload = _read_json_input(
            payload_file=getattr(args, "payload_file", None),
            read_stdin=bool(getattr(args, "json_stdin", False)) or not getattr(args, "payload_file", None),
            required=True,
        )
        if not str(payload.get("source_node") or "").strip():
            payload = dict(payload)
            payload["source_node"] = str(payload.get("transport") or "remote-cli").strip() or "remote-cli"
        repo_hint = Path(str(payload["repo_root"])).expanduser().resolve() if payload.get("repo_root") else None
        db = _resolve_db_path(args, repo_hint)
        res = _remote_node.remote_accept(
            store=KapiStore(db),
            payload=payload,
            require_scheduler=not bool(args.no_require_scheduler),
            skip_preflight=bool(args.skip_preflight),
        )
        _io.emit(res)
    except ConflictError as exc:
        _io.emit_error("conflict", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("invalid_submission_payload", str(exc), exit_code=1)


def cmd_remote_status(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        req = _read_json_input(read_stdin=bool(getattr(args, "json_stdin", False)) or (args.goal_id is None and not sys.stdin.isatty()), required=False)
        goal_id = args.goal_id or str(req.get("goal_id") or "").strip()
        if not goal_id:
            raise ValueError("goal_id is required")
        store = KapiStore(_resolve_db_path(args))
        res = _remote_node.remote_status(store=store, goal_id=goal_id)
        _io.emit(res)
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("remote_status_failed", str(exc), exit_code=1)


def cmd_remote_cancel(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        req = _read_json_input(
            read_stdin=bool(getattr(args, "json_stdin", False))
            or ((args.goal_id is None or args.revision is None) and not sys.stdin.isatty()),
            required=False,
        )
        goal_id = args.goal_id or str(req.get("goal_id") or "").strip()
        if not goal_id:
            raise ValueError("goal_id is required")
        raw_rev = args.revision if args.revision is not None else req.get("expected_revision", req.get("revision"))
        if raw_rev is None or isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
            raise ValueError("revision must be an integer")
        reason = args.reason if args.reason is not None else str(req.get("reason") or "remote_cancel")
        store = KapiStore(_resolve_db_path(args))
        res = _remote_node.remote_cancel(store=store, goal_id=goal_id, expected_revision=raw_rev, reason=reason)
        _io.emit(res)
    except ConflictError as exc:
        _io.emit_error("conflict", str(exc), exit_code=1)
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("remote_cancel_failed", str(exc), exit_code=1)


def cmd_remote_export_bundle(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        req = _read_json_input(read_stdin=bool(getattr(args, "json_stdin", False)) or (args.goal_id is None and not sys.stdin.isatty()), required=False)
        goal_id = args.goal_id or str(req.get("goal_id") or "").strip()
        if not goal_id:
            raise ValueError("goal_id is required")
        store = KapiStore(_resolve_db_path(args))
        res = _remote_node.remote_export_bundle(store=store, goal_id=goal_id)
        _io.emit(res)
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("remote_export_bundle_failed", str(exc), exit_code=1)


def cmd_remote_decisions(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        req = _read_json_input(read_stdin=bool(getattr(args, "json_stdin", False)) or (args.goal_id is None and not sys.stdin.isatty()), required=False)
        goal_id = args.goal_id or str(req.get("goal_id") or "").strip() or None
        include_delivered = bool(req.get("include_delivered", True))
        if bool(getattr(args, "no_delivered", False)):
            include_delivered = False
        store = KapiStore(_resolve_db_path(args))
        res = _remote_node.remote_decisions(store=store, include_delivered=include_delivered, goal_id=goal_id)
        _io.emit(res)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("remote_decisions_failed", str(exc), exit_code=1)


def cmd_remote_decide(args: argparse.Namespace) -> None:
    from . import remote_node as _remote_node

    try:
        payload = _read_json_input(
            payload_file=getattr(args, "payload_file", None),
            read_stdin=bool(getattr(args, "json_stdin", False)) or not getattr(args, "payload_file", None),
            required=True,
        )
        store = KapiStore(_resolve_db_path(args))
        res = _remote_node.remote_decide(store=store, payload=payload)
        _io.emit(res)
    except ConflictError as exc:
        _io.emit_error("conflict", str(exc), exit_code=1)
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except (ValueError, FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        _io.emit_error("invalid_decision_payload", str(exc), exit_code=1)


def cmd_hub(args: argparse.Namespace) -> None:
    from . import control_plane as _control_plane
    from . import hub as _hub

    try:
        tok_path = Path(args.token_file).expanduser() if args.token_file else None
        token = (
            args.token.strip()
            if isinstance(args.token, str) and args.token.strip()
            else _control_plane.load_or_create_token(tok_path, create=bool(args.init_token))
        )
        reg_path = Path(args.registry).expanduser() if getattr(args, "registry", None) else None
        nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
        server = _hub.make_hub_server(
            host=args.bind,
            port=int(args.port),
            token=token,
            registry_path=reg_path,
            nodes_path=nodes_path,
            include_remote=bool(getattr(args, "all_nodes", False)),
            allow_unsafe_bind=bool(getattr(args, "allow_unsafe_bind", False)),
            max_budget_bump_usd=float(getattr(args, "max_budget_bump_usd", 200.0)),
        )
        actual_host, actual_port = server.server_address[0], int(server.server_address[1])
        fmt_host = f"[{actual_host}]" if ":" in str(actual_host) and not str(actual_host).startswith("[") else str(actual_host)
        _io.warn(
            f"Kapi {__version__} Federated Decision Hub listening on http://{fmt_host}:{actual_port} "
            f"(Bearer auth enabled, remote={'ON' if args.all_nodes else 'OFF'})"
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    except Exception as exc:
        _io.emit_error("hub_failed", str(exc), exit_code=1)


def _format_inbox_text(inbox: dict) -> str:
    summary = inbox.get("summary") or {}
    lines = [
        f"Kapi Inbox — NEEDS YOU: {summary.get('needs_you', 0)} | "
        f"DELIVERED: {summary.get('delivered', 0)} | "
        f"RUNNING: {summary.get('running', 0)} | "
        f"WAITING_AUTO: {summary.get('waiting_auto', 0)}"
    ]
    nodes = inbox.get("node_health") or []
    if nodes:
        node_str = ", ".join(f"{n.get('node_id')}={n.get('status')}" for n in nodes)
        lines.append(f"Nodes: {node_str}")
    items = inbox.get("items") or []
    if not items:
        lines.append("All clear — no pending decisions or deliverables.")
        return "\n".join(lines)
    for it in items:
        prio = f"P{it.get('priority', '?')}"
        cat = str(it.get("category") or it.get("kind") or "item")
        node = str(it.get("node_id") or "local")
        gid = str(it.get("goal_id") or "")
        rev = it.get("goal_revision")
        title = str(it.get("title") or it.get("goal_title") or gid)
        extra = ""
        det = it.get("details") if isinstance(it.get("details"), dict) else {}
        if det.get("needed_usd") is not None:
            extra += f" needed=${float(det['needed_usd']):.2f}"
        if it.get("decision_id"):
            extra += f" approval={it['decision_id']}"
        if det.get("blocking_count"):
            extra += f" blocking={int(det['blocking_count'])}"
        if it.get("facts_digest"):
            extra += f" facts={str(it['facts_digest'])[:12]}"
        lines.append(f"[{prio} {cat}] ({node}) {gid} rev={rev}: {title}{extra}")
        bf_list = det.get("blocking_findings") if isinstance(det.get("blocking_findings"), list) else []
        for bf in bf_list[:3]:
            if isinstance(bf, dict):
                lines.append(
                    f"    - [{bf.get('severity', 'high')}] {bf.get('file', '?')}:{bf.get('line', '?')} — {str(bf.get('issue') or '')[:120]}"
                )
    return "\n".join(lines)


def cmd_inbox(args: argparse.Namespace) -> None:
    from . import hub as _hub

    try:
        db_raw = getattr(args, "db", None)
        local_stores = [Path(db_raw).expanduser()] if db_raw else None
        reg_path = Path(args.registry).expanduser() if getattr(args, "registry", None) else None
        nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
        res = _hub.collect_inbox(
            local_stores=local_stores,
            registry_path=reg_path,
            nodes_path=nodes_path,
            include_remote=bool(getattr(args, "all_nodes", False)),
            include_delivered=not bool(getattr(args, "no_delivered", False)),
            goal_id=getattr(args, "goal_id", None),
        )
        if bool(getattr(args, "as_json", False)):
            _io.emit(res)
        else:
            print(_format_inbox_text(res))
    except Exception as exc:
        _io.emit_error("inbox_failed", str(exc), exit_code=1)


def cmd_inbox_decide(args: argparse.Namespace) -> None:
    from . import hub as _hub
    from . import remote_node as _remote_node

    try:
        db_raw = getattr(args, "db", None)
        reg_path = Path(args.registry).expanduser() if getattr(args, "registry", None) else None
        nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
        res = _hub.execute_hub_decision(
            item_id=getattr(args, "item_id", None),
            node_id=str(getattr(args, "node", "local") or "local"),
            db_path=Path(db_raw).expanduser() if db_raw else None,
            goal_id=args.goal_id,
            decision_id=getattr(args, "approval_id", None),
            decision=args.decision,
            expected_revision=int(args.revision),
            facts_digest=getattr(args, "facts_digest", None),
            idempotency_key=args.idempotency_key,
            add_total_budget_usd=getattr(args, "add_budget_usd", None),
            add_daily_budget_usd=getattr(args, "add_daily_budget_usd", None),
            add_max_rounds=getattr(args, "add_rounds", None),
            retry_failed_tasks=bool(getattr(args, "retry_failed", False)),
            switch_generator=getattr(args, "switch_generator", None),
            resume_goal=not bool(getattr(args, "no_resume", False)),
            note=str(getattr(args, "note", "") or ""),
            caller_host=_resolved_caller(args),
            nodes_path=nodes_path,
            registry_path=reg_path,
        )
        _io.emit(res)
    except ConflictError as exc:
        _io.emit_error("conflict", str(exc), exit_code=1)
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)
    except _remote_node.RemoteNodeError as exc:
        _io.emit_error(exc.code, str(exc), exit_code=1)
    except ValueError as exc:
        _io.emit_error("invalid_decision", str(exc), exit_code=1)
    except Exception as exc:
        _io.emit_error("inbox_decide_failed", str(exc), exit_code=1)


def cmd_mcp(args: argparse.Namespace) -> None:
    from . import mcp_server as _mcp_server

    db_path = Path(args.db).expanduser() if getattr(args, "db", None) else None
    reg_path = Path(args.registry).expanduser() if getattr(args, "registry", None) else None
    nodes_path = Path(args.nodes_file).expanduser() if getattr(args, "nodes_file", None) else None
    ro_flag = bool(getattr(args, "readonly", False))
    adv_flag = bool(getattr(args, "advisor", False))
    if ro_flag and adv_flag:
        _io.emit_error("invalid_args", "cannot combine --readonly and --advisor modes", exit_code=2)
        return
    rc = _mcp_server.serve_stdio(
        db_path=db_path,
        registry_path=reg_path,
        nodes_path=nodes_path,
        readonly=ro_flag,
        advisor=adv_flag,
        advisor_source=getattr(args, "advisor_source", None),
        include_gate=bool(getattr(args, "gate", False)),
    )
    if rc:
        raise SystemExit(rc)


def cmd_pulse(args: argparse.Namespace) -> None:
    from . import lifecycle as _lifecycle

    try:
        res = _lifecycle.build_project_pulse(
            args.repo,
            base_branch=getattr(args, "base_branch", None),
            days=int(getattr(args, "days", 7) or 7),
            max_branches=int(getattr(args, "max_branches", 12) or 12),
        )
        if str(getattr(args, "output_format", "json") or "json") == "markdown":
            print(_lifecycle.format_pulse_markdown(res), end="")
        else:
            _io.emit(res)
    except Exception as exc:
        _io.emit_error("pulse_failed", str(exc), exit_code=1)


def cmd_start(args: argparse.Namespace) -> None:
    from . import lifecycle as _lifecycle

    try:
        res = _lifecycle.start_workspace(
            args.repo,
            branch_name=args.branch,
            base_branch=getattr(args, "base_branch", None),
            worktree_path=getattr(args, "worktree_path", None),
            fetch=not bool(getattr(args, "no_fetch", False)),
            pull_base=not bool(getattr(args, "no_pull_base", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if str(getattr(args, "output_format", "json") or "json") == "markdown":
            sync = res.get("sync") or {}
            sync_tag = "updated" if sync.get("base_updated") else "up-to-date"
            print(
                f"# Kapi Start — `{res['branch']}`\n\n"
                f"- **Worktree**: `{res['worktree_path']}`\n"
                f"- **Base**: `{res['base_branch']}` @ `{str(res.get('base_sha') or '')[:12]}` ({sync_tag})\n"
                f"- **Dry Run**: `{str(bool(res.get('dry_run'))).lower()}`\n\n"
                + _lifecycle.format_pulse_markdown(res["pulse"]),
                end="",
            )
        else:
            _io.emit(res)
    except Exception as exc:
        _io.emit_error("start_failed", str(exc), exit_code=1)


def cmd_land(args: argparse.Namespace) -> None:
    from . import lifecycle as _lifecycle

    try:
        res = _lifecycle.land_branch(
            args.repo,
            target_branch=getattr(args, "target_branch", None),
            base_branch=getattr(args, "base_branch", None),
            strategy=str(getattr(args, "strategy", "auto") or "auto"),
            fetch=not bool(getattr(args, "no_fetch", False)),
            require_gate=not bool(getattr(args, "skip_gate_check", False)),
            cleanup_worktree=not bool(getattr(args, "keep_worktree", False)),
            delete_branch=not bool(getattr(args, "keep_branch", False)),
            push=bool(getattr(args, "push", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        _io.emit(res)
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("land_failed", str(exc), exit_code=1)
