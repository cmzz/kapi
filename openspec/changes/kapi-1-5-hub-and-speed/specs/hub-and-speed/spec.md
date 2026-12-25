## ADDED Requirements

### Requirement: Federated Human Decision Hub (`kapi hub` / `kapi inbox`)
Kapi SHALL provide a zero-dependency federated Human Decision Hub (`src/kapi/v3/hub.py`) that aggregates actionable decisions across registered local stores and reachable remote nodes while keeping every repository SQLite DB as the single authoritative writer.

#### Scenario: Unified inbox surfaces approvals, non-approval blockers, and delivered artifacts
- WHEN local repositories have pending `human_approvals`, non-approval `needs_human` or `awaiting_coordinator` Goals, and `verified` Goals
- THEN `kapi inbox --json` and `GET /api/v1/inbox` SHALL return all items in priority order (`NEEDS YOU` approvals & blockers before `DELIVERED` and `RUNNING`), including structured shortfall fields (`needed_usd`, `suggested_add_usd`), `facts_digest`, and `allowed_actions`, while excluding ephemeral temp test DBs.

#### Scenario: Owner-routed CAS decision prevents double-spend and stale approval
- WHEN two clients submit concurrent decisions or a client submits a stale `facts_digest` or conflicting `command_digest` on the same `idempotency_key`
- THEN the owning store SHALL commit at most once and reject stale or conflicting requests with `ConflictError` (HTTP `409`).

#### Scenario: Offline remote node fails closed
- WHEN a configured remote node in `~/.kapi/nodes.toml` is unreachable during `kapi inbox --all-nodes` or `POST /api/v1/inbox/decide`
- THEN the inbox SHALL mark that node `offline` without blocking reachable nodes, and any write/decision targeting the offline node SHALL fail closed with `remote_node_offline`.

### Requirement: True Local Async Parallelism and Zero Cross-Goal Head-of-Line Blocking
Kapi SHALL execute eligible local tasks up to `max_concurrency` and independent active Goals concurrently via `src/kapi/v3/scheduler.py` without blocking outbound notifications.

#### Scenario: Multiple independent local tasks and Goals run concurrently
- WHEN a local Goal has `max_concurrency=4` with 4 independent tasks or two independent Goals are active in the same scheduler
- THEN `scheduler.py` SHALL dispatch concurrent workers in isolated worktrees simultaneously, promote verified candidates serially through `merge_queue_v3`, wake immediately upon worker completion, and deliver Outbox notifications independently within 2 seconds.

#### Scenario: Default `from-spec` verification uses `verifier_review="final"`
- WHEN `kapi goal from-spec` runs without explicit `--verifier-review`
- THEN it SHALL default to `verifier_review="final"` so intermediate tasks promote immediately after deterministic Oracle and full cross-vendor LLM review runs once before `goal_verified`.

### Requirement: Selective Interruption Notification Policy
Kapi SHALL classify outbound notifications into `immediate`, `digest`, and `silent` tiers to eliminate routine progress spam while guaranteeing timely alerts for human-blocking decisions.

#### Scenario: Routine events and retries are silenced while blocking approvals alert immediately
- WHEN 50 routine attempt/task events, 3 verified Goals, and 1 blocking approval occur
- THEN default selective interruption SHALL emit immediate alert only for the blocking approval and coalesce verified completions into a single grouped delivery summary.

### Requirement: Hot-Path Self-Evolution Decoupling and Prompt Prefix Stability
Kapi SHALL disable optional `remember`/`learning`/`experience`/`evaluation` hooks on the scheduler hot path by default (opt-in via `KAPI_ENABLE_SELF_EVOLUTION=1`), place immutable rules ahead of volatile per-attempt fields in worker prompts, and bound host-native completion reports.

#### Scenario: Hot path runs with zero self-evolution overhead when disabled
- WHEN `KAPI_ENABLE_SELF_EVOLUTION` is unset
- THEN `daemon.reconcile_goal` and `daemon.run_tick` SHALL skip optional `learning`/`remember`/`experience` hooks cleanly with zero regression on core goal execution.

#### Scenario: Worker prompt keeps static prefix byte-identical across tasks
- WHEN `_build_worker_prompt` generates prompts for two different tasks or retries of the same Goal
- THEN the leading immutable Zero-Trust delivery rules prefix SHALL be byte-identical, with task subject, best metric, scratch path, and prior diagnostics placed in the trailing section.

### Requirement: Ultra-Thin Stdio MCP Server (`kapi mcp`)
Kapi SHALL expose a pure-stdlib JSON-RPC 2.0 stdio MCP server (`src/kapi/v3/mcp_server.py`) with at most 5 read/propose tools and zero silent approval mutation tools.

#### Scenario: MCP server serves 5 read/propose tools and refuses approval mutation
- WHEN an MCP client connects to `kapi mcp` and calls `initialize`, `tools/list`, and `tools/call`
- THEN it SHALL expose `kapi_inbox_list`, `kapi_decision_inspect`, `kapi_goal_status`, `kapi_task_next`, and `kapi_task_submit`, and SHALL NOT expose any approval-signing tool.
