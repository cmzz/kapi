# Kapi v1.5.0: Federated Human Decision Hub, True Local Async Parallelism, Hot-Path Decoupling & Ultra-Thin MCP

## Why

Empirical profiling across Ethan's real `~/.kapi/v3/*/kapi-v3.db` ledgers (`stage1-portable-persistence`, `luna-phase3a`, `voicecard`, `zero-backend-demo-engine`) combined with a Buro 4-seat × Codex (`gpt-6.3-astra`) source audit against MiniMax Code's Three-Layer Efficiency framework (`arXiv:2612.13801`) revealed four concrete bottlenecks driving Ethan's primary pain ("Kapi feels too slow, and I have to jump across Orca/AGY/Mac Mini windows to confirm things"):

1. **Human Attention Tax (Up to 3.7 hours lost per Goal waiting on hidden approvals)**:
   - `control_plane.py` is pinned to a single repository SQLite DB; `remote_node.py` lacks remote decision verbs; non-approval `needs_human` and `awaiting_coordinator` blockers do not appear in `/api/approvals`; mobile UI drops structured `needed_usd` and forces `resume_goal=True` without budget/round controls.
2. **False Local Concurrency & Cross-Goal Head-of-Line Blocking**:
   - `daemon.py:3949,4271,5166` executes `ready[0]` synchronously and iterates `target_ids` serially—one slow task blocks sibling tasks in the same Goal, unrelated Goals in the same daemon, and outbound Outbox notifications.
   - `from_spec.py` defaults to `verifier_review="milestone"`, adding 78s–180s of synchronous LLM review to every intermediate task commit instead of running fast deterministic Oracle per task and cross-vendor LLM review once at `final`.
3. **20k-Line Hot-Path Coupling ("Holding-Cost Paradox")**:
   - Nearly 20,000 lines of `remember`/`learning`/`experience`/`evaluation`/`outcomes` hooks run synchronously on every daemon tick and reconcile, causing latency jitter and recurring regressions.
4. **Prompt Cache Invalidation & Unbounded Coordinator Reports**:
   - `daemon.py::_build_worker_prompt` places volatile per-task/per-attempt fields ahead of immutable Zero-Trust rules, breaking prefix cache sharing; `host_driver.py` emits unbounded Oracle/report tails; hosts lack a lightweight read-only MCP bridge.

## What Changes

1. **Federated Human Decision Hub (`src/kapi/v3/hub.py`, `kapi hub`, `kapi inbox`)**:
   - Explicit local store registry (`~/.kapi/hub.toml`, automatically filtering ephemeral `/tmp` & `/var/folders` test DBs) + read-only federation across reachable `~/.kapi/nodes.toml` remote nodes (Fail-Closed read-only display when offline; zero split-brain).
   - Unified `AttentionItem` projection surfacing ALL human blockers (`human_approvals` with typed shortfall/budget/rounds fields, non-approval `needs_human`, `awaiting_coordinator`, and `verified` deliverables ready to `fetch`).
   - Owner-routed CAS `decide_decision` verifying `goal_revision`, `facts_digest`, and full `command_digest` idempotency; upgraded Hub Web UI (`GET /api/v1/inbox`, `POST /api/v1/inbox/decide`) + remote transport verbs (`list_decisions`, `get_decision`, `decide_decision`).
2. **True Local Async Parallelism & Attention-Aware Notifications (`src/kapi/v3/scheduler.py`, `notifications.py`, `from_spec.py`)**:
   - Bounded async execution pool (`ThreadPoolExecutor`) for local `kapi daemon run` & `kapi serve`: runs up to `max_concurrency` tasks concurrently inside a local Goal AND runs independent Goals concurrently with an independent Outbox notification pump and immediate completion wake-up.
   - Default `verifier_review="final"` in `from_spec.py` (deterministic Oracle on every task; full cross-vendor LLM read-only review once at `final`; `--verifier-review milestone|always|off` preserved).
   - Selective interruption policy (`immediate` / `digest` / `silent`) with persistent per-incident dedup.
3. **Hot-Path Decoupling & Context Efficiency (`daemon.py`, `host_driver.py`)**:
   - Gate all `remember`/`learning`/`experience`/`evaluation` hot-path hooks behind explicit opt-in `KAPI_ENABLE_SELF_EVOLUTION=1` (default OFF on the scheduler hot path; explicit CLI commands & opt-in tests unchanged).
   - Reorder `_build_worker_prompt` to put immutable Zero-Trust rules & contract prefix FIRST and volatile task/metric/scratch/retry details LAST.
   - Cap `host_driver.py::submit_attempt` report tails (`<= 4,000` chars head+tail with artifact path pointer).
4. **Ultra-Thin Stdio MCP Server (`src/kapi/v3/mcp_server.py`, `kapi mcp`)**:
   - Pure stdlib JSON-RPC 2.0 stdio MCP server exposing exactly 5 read/propose tools (`kapi_inbox_list`, `kapi_decision_inspect`, `kapi_goal_status`, `kapi_task_next`, `kapi_task_submit`) with zero silent approval authority (approvals stay human-only via Hub Web UI or CLI).

## Non-Goals

- Zero new external Python dependencies (pure stdlib).
- No modification to `DDL_31` schema string.
- No always-on LLM coordinator writing to `KapiStore`, no BYOB debate room UI, no built-in JS PTC or GUI perception loop, no bypass of host-native OS permission prompts.
