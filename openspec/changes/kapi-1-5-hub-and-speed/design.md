# Design: Kapi v1.5.0 — Federated Hub, Local Async Parallelism, Hot-Path Decoupling & Stdio MCP

## 1. Architectural Invariants

1. **Zero Split-Brain (Federated Reads, Owner-Routed CAS Writes)**:
   - Each repository keeps its single-writer SQLite DB (`~/.kapi/v3/<slug>/kapi-v3.db`); each remote node keeps its authoritative SQLite DB.
   - `hub.py` NEVER maintains a second writable copy of goals or approvals. It discovers registered local DBs (`~/.kapi/hub.toml` + safe non-temp `~/.kapi/v3/` discovery) and queries remote nodes via `RemoteNodeTransport`.
   - Every decision card carries `{node_id, store_id, goal_id, decision_id, goal_revision, facts_digest, kind, allowed_actions}`. Decisions route strictly to the owning store/node with CAS fencing (`goal_revision` + `facts_digest` + full `command_digest` idempotency). Offline remote nodes render read-only and refuse writes (`remote_node_offline`, Fail-Closed).
2. **Zero External Dependencies & `DDL_31` Preservation**:
   - Pure Python stdlib (`concurrent.futures`, `threading`, `http.server`, `json`, `hashlib`, `sys`, `tomllib`).
   - `DDL_31` in `store.py` remains byte-for-byte identical.
3. **Zero-Trust Verification Unchanged**:
   - Every task candidate still runs inside an isolated Git worktree, destroys `$KAPI_SCRATCH_DIR` fail-closed before Oracle, passes independent clean-checkout Oracle, and promotes through serial `merge_queue_v3`.
   - `from_spec.py` changes default `verifier_review` from `"milestone"` to `"final"` so intermediate tasks promote immediately after deterministic Oracle (2–15s) while full cross-vendor LLM review runs once before `goal_verified`.

## 2. Module Architecture

### 2.1 `src/kapi/v3/hub.py`
- **Registry (`~/.kapi/hub.toml`)**:
  - `register_local_store(db_path, repo_root)` records real local stores atomically (`0o600`), automatically ignoring ephemeral temp directories (`/tmp/`, `/private/tmp/`, `/var/folders/`, `pytest-`).
  - `discover_local_stores()` merges explicit `~/.kapi/hub.toml` entries with non-temp `~/.kapi/v3/*/kapi-v3.db` directories that contain at least one Goal.
- **Unified Attention Projection (`collect_inbox`)**:
  - Scans each local store (read-only snapshot) and optionally each configured remote node (`include_remote=True`, bounded per-node timeout, marking unreachable nodes in `node_health` as `offline` without failing the inbox).
  - Emits prioritized `AttentionItem` records sorted by `(priority, created_at)`:
    - `P0` (`needs_human` / `approval`): pending `human_approvals` with structured `budget_shortfall` (`current_total`, `committed_usd`, `needed_usd`, `suggested_add_usd`), `rounds_shortfall`, `facts_digest`, `allowed_actions`.
    - `P1` (`blocker` / `coordinator_disconnect`): Goals in `phase in ("needs_human", "paused", "paused_budget")` lacking an open `human_approvals` row (e.g. baseline failure, `awaiting_coordinator`, `worker_auth_error`), exposing structured `blocked_code`, `last_error`, and actionable recovery options (`resume`, `retry_failed`, `amend_task`).
    - `P2` (`delivered`): recently `verified` Goals with checkpoint SHA, pass counts, and `fetch` command (Kapi's `/library` equivalent).
    - Summary counts for `running` and `waiting_auto` (`daily` wait with `wake_at`).
- **Owner-Routed Typed Decision Execution (`execute_hub_decision`)**:
  - Computes canonical `command_digest = sha256(canonical_json({decision, add_total_budget_usd, add_daily_budget_usd, add_max_rounds, retry_failed_tasks, resume_goal, note}))`.
  - Checks `facts_digest` against current authoritative approval/goal state (returns `409` `ConflictError("stale_decision_facts")` on drift).
  - Enforces full-command idempotency: same `(idempotency_key, command_digest)` replays safely; same `idempotency_key` with different `command_digest` raises `ConflictError`.
  - Routes local items to `HostStore(db_path, host=caller_host)` and remote items to `RemoteNodeTransport.decide_decision(...)` (Fail-Closed if node offline).
- **Hub HTTP Server (`make_hub_server`)**:
  - Extends `control_plane.py` auth/CSRF/bind invariants (constant-time Bearer, `X-Kapi-Action: 1`, loopback/private/Tailscale only, XSS-safe DOM `textContent`).
  - Serves `GET /` (prioritized Mobile/Desktop Decision Hub SPA with `NEEDS YOU` / `DELIVERED` / `RUNNING` tabs, typed budget/round increment inputs, retry-safe client idempotency key per card, offline node badges), `GET /api/v1/inbox`, `GET /api/v1/inbox/<item_id>`, `POST /api/v1/inbox/decide`, and `GET /health`.

### 2.2 `src/kapi/v3/scheduler.py` (True Local Async Parallelism & Zero-HOL)
- **Decoupled from `daemon.py` monolith**:
  - `run_async_scheduler_loop(store, ..., max_goal_workers=4, poll_sec=5.0, notify_config=None)` replaces serial `for gid in target_ids: run_tick(...)` blocking!
  - **Intra-Goal Local Concurrency**: When a local Goal has `max_concurrency > 1` and multiple tasks are selectable via `merge_queue_v3.select_parallel_ready_tasks`, `scheduler.py` reserves & dispatches up to `available_slots` workers concurrently on a bounded `ThreadPoolExecutor`, each inside its own isolated Git worktree, then feeds finished candidates sequentially through `merge_queue_v3.verify_and_promote_rebased_candidate` under the per-goal Git lock!
  - **Cross-Goal Zero-HOL**: Independent active Goals execute concurrently on the bounded pool (bounded per-repo lock prevents conflicting git operations on the same repo while independent repos run freely in parallel).
  - **Event-Driven Immediate Wake**: A `threading.Condition` wakes the admission loop immediately whenever ANY worker future finishes (eliminating 5-second idle poll gaps between tasks).
  - **Independent Outbox Pump Thread**: Drains `notification_outbox` on its own lightweight daemon thread (1s interval + wake signal), guaranteeing `< 2s` alert latency even while workers run 10-minute tasks.

### 2.3 Attention-Aware Selective Interruption (`src/kapi/v3/notifications.py`)
- Classifies outbox events into three tiers (`classify_interruption_tier`):
  - `immediate`: `approval.requested`, `goal.needs_human`, `goal.paused_budget`, `goal.failed` (recovery exhausted) — sent immediately with persistent `(goal_id, kind, revision)` incident dedup.
  - `digest`: `goal.verified`, `checkpoint.verified` — batched into a grouped delivery summary rather than spamming per-task messages.
  - `silent`: routine intermediate attempts, auto-retries remaining, automatic daily budget wake waits — recorded in ledger/inbox without interrupting the human.

### 2.4 Hot-Path Decoupling & Prefix-Cache Ordering (`src/kapi/v3/daemon.py`, `src/kapi/v3/host_driver.py`)
- **`self_evolution_hot_path_enabled()`**: Returns `True` ONLY when `KAPI_ENABLE_SELF_EVOLUTION` is explicitly truthy (`1`/`true`/`yes`). All `learning.optional(...)` calls inside `daemon.py` hot paths (`reconcile_goal`, `run_tick`, `run_daemon_loop`) become zero-cost no-ops by default while preserving `kapi learn` CLI and all opt-in tests.
- **Prefix-Cache Friendly `_build_worker_prompt`**:
  1. Immutable Zero-Trust delivery rules & adapter instructions (byte-identical across tasks & retries!)
  2. Stable Goal title, objective, protected paths, contract scenario IDs
  3. Task-specific instructions, allowed write scopes, dependencies
  4. Volatile attempt tail: current best metric, `$KAPI_SCRATCH_DIR`, prior attempt diagnostics.
- **Bounded 4k Completion Reports**: `host_driver.py::submit_attempt` bounds `oracle_receipt` stdout/stderr tails and returns a compact `report_summary` (`<= 4,000` chars head+tail + `archived_patch` pointer on rejection).

### 2.5 Ultra-Thin Stdio MCP Server (`src/kapi/v3/mcp_server.py`)
- Stdlib-only newline-delimited JSON-RPC 2.0 MCP server (`kapi mcp`) implementing `initialize`, `notifications/initialized`, `tools/list`, `tools/call`.
- Exposes exactly 5 low-tax tools (`kapi_inbox_list`, `kapi_decision_inspect`, `kapi_goal_status`, `kapi_task_next`, `kapi_task_submit`).
- Explicitly omits any write-approval tool so LLM agents inside AGY/Orca/Claude/Codex can surface decisions & submit work without ever gaining silent self-approval capability.
