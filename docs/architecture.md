# Kapi Architecture

Kapi is a **zero-trust harness and control plane** for AI coding agents. It separates specification review, isolated code execution, independent verification, budget accounting, multi-harness parallelism, and evidence-gated learning into deterministic, auditable layers.

## 1. Dual Independent Review Loops

Kapi enforces two distinct feedback loops so neither requirements nor code are self-graded:

1. **Specification Loop (`/kapi-spec`, `src/kapi/spec_pipeline.py`)**
   - `kapi-spec-writer` drafts OpenSpec artifacts (`proposal.md`, `design.md`, `specs/`, `tasks.md`) under a **blind rubric** — the generator prompt never contains the review rubric or findings taxonomy.
   - Validation runs in strict order: `openspec validate --strict` → deterministic `[spec_review] gate_cmd` → independent cross-vendor LLM semantic review → bounded fix loop.
2. **Implementation & Verification Loop (`/kapi-goal` & `/kapi-run`)**
   - **Durable Goals (`/kapi-goal`)**: Workers run inside isolated Git worktrees bounded by explicit `write_scopes` and SHA-pinned `protected_paths`. Candidate commits are verified on a **clean checkout** by an Independent Oracle (`src/kapi/v3/oracle.py`, including Python test-tampering detection via `src/kapi/test_tampering.py`), with optional cross-vendor model review (`--verifier-review milestone|always`).
   - **Classic In-Session Runs (`/kapi-run`)**: Executes the 6-stage interactive/`--auto` loop (`init → plan → implement → review → fix → archive`) with mandatory cross-vendor `kapi review run` gating archive on `blocking == 0`.

## 2. Seven-Stage Durable Delivery & Evolution Lifecycle

The durable runtime (`src/kapi/v3/store.py`, `daemon.py`, `host.py`) is backed by a single-writer SQLite goal store (`~/.kapi/v3/<repo>/kapi-v3.db`):

1. **Commit** — Preview and digest-pin the base commit, OpenSpec scenarios, write scopes, protected paths, oracle command, executor profiles, and budget caps.
2. **Plan** — Register DAG tasks with stable keys (and optional per-task harness routing) and start atomically with `--plan-digest` and `--start-key`.
3. **Dispatch** — Atomically reserve budget in the ledger and spawn the worker in an isolated Git worktree.
4. **Settle** — Seal worktree edits into a candidate commit and settle actual worker spend from native agent usage streams (`router.py`) against the pre-dispatch reservation (always settles on pass or fail; unknown cost never counts as free).
5. **Verify** — Run the Independent Oracle on a clean checkout (plus optional cross-vendor evidence review). Protected-path modifications, Python test deletion/skipping (`test_tampering.py`), scope violations, or stale receipts fail closed and route back to Stage 3 (or trigger replanning/escalation when retries exhaust).
6. **Deliver** — Promote only verified commits with matching receipts via `ff-only CAS`. Kapi never silently pushes, merges, or archives on its own.
7. **Evolve *(opt-in)*** — Record verified outcomes into project-private memory, synthesize paired `SKILL.md` + `tool.json` checkers, validate via A/B/C trials, and roll out winners (`shadow -> canary -> active`) into future `Plan` and `Dispatch` cycles.

Crash recovery (`reconcile_goal`) handles all three fault points idempotently: expired lease before commit, crash after commit before receipt, and crash after receipt before promotion.

## 3. Heterogeneous Multi-Harness Execution (`--runtime orca`)

Kapi supports **20 built-in executor profiles** (`src/kapi/v3/router.py`) and **4 native host plugins** (Claude Code, Codex, Antigravity, Kimi Code) plus CLI and Orca (`--host orca`).

When running with `--runtime orca` (`src/kapi/v3/external_backend.py`, `orca_client.py`, `orca_worker.py`, `merge_queue_v3.py`):
- **Single Source of Truth**: Kapi SQLite owns Goal state, DAG, leases, budget ledger, approvals, and branch promotion; Orca runs/tasks/gates are projections.
- **Transport ⊥ Vendor**: Orca is a runtime transport, never a vendor mask. Cross-vendor verification and cost tiering remain strictly enforced.
- **Disjoint-Scope Parallelism & v3 Serial Merge Queue**: Concurrent tasks with strictly disjoint normalized `write_scopes` execute in parallel worktrees up to `--max-concurrency N`. Completed candidates enter a serial Merge Queue: isolated `rebase` onto `goal_branch` → scope & protected-path re-verification → Independent Oracle re-run → `ff-only CAS` promote. Conflicts or regressions trigger automatic eviction.
- **Session Attach & Fail-Closed Fencing**: Disconnecting transitions safely to `awaiting_coordinator` and resumes via `kapi goal attach --host orca`. Unconfirmed stops lock workspaces in `fenced_unknown` to prevent duplicate spawns.

### Auto-Detected Host Environments (`kapi goal env`)

`src/kapi/v3/host.py::detect_environment()` performs a read-only environment probe (never mutates state, never echoes env values) across six host tiers, extensible through `src/kapi/v3/external_backend.py`:

1. **Orca orchestration terminal** (`ORCA_TERMINAL_HANDLE` + `orca`/`orca-dev`/`orca-ide` CLI; also detects nested `inner_host`) -> `--runtime orca` async multi-harness parallelism with serial Merge Queue (requires explicit `--budget-policy soft`).
2. **Antigravity (AGY)** (`ANTIGRAVITY_*` / `AGY_*`) -> `--host agy --runtime local` with `--revision` approval gates (never enables `automatic_swarm` silently).
3. **Claude Code** (`CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT`) -> `--host claude --runtime local` (or recommends `--runtime orca` when nested inside Orca).
4. **Codex CLI** (`CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX`) -> `--host codex --runtime local` with native JSONL event parsing (`cli_events.py`).
5. **Kimi CLI** (`KIMI_CLI` / `KIMI_SESSION_ID`) -> `--host kimi --runtime local`.
6. **Plain terminal / CI / desktop (`cli`)** -> `--runtime local` (strict `hard` budget cap) or `handoff` / `t3` external thread recovery.

## 4. Evidence-Gated Self-Evolution (`Remember + Improve`)

Opt-in project-private learning (`src/kapi/v3/remember.py`, `learning.py`, `evolution.py`, `evaluation.py`, `skill_trial.py`):
- **Structured Memory**: Records verified task outcomes without copying raw untrusted logs into skill text.
- **Paired Synthesis**: Generates constrained `SKILL.md` guidance alongside deterministic `tool.json` checker rules.
- **A/B/C Controlled Evaluation**: Compares baseline vs. baseline + skill vs. baseline + equal-length irrelevant text under identical model and budget constraints.
- **Staged Rollout**: Authorized candidates advance through `shadow → canary (10/25/50%) → active` and automatically demote on regression or source revocation.

## 5. Controlled Collaboration Probes (`kapi collaboration`)

`src/kapi/v3/collaboration.py` and `collab_local.py` implement a read-only three-arm comparison protocol (`solo`, `relay`, `swarm`) with pinned digests, identical budgets/timeouts, and offline event-stream capability auditing for `codex` and `agy`.

## 6. Classic In-Session Workflow (`/kapi-run`)

For interactive or `--auto` single-session runs, the classic 6-stage pipeline (`init → plan → implement → review → fix → archive`) provides DAG layer scheduling, `kapi auto-decide`, parallel merge queue (`src/kapi/merge_queue.py`), and cross-run telemetry (`/kapi-analyze`). Historical v2 design notes are archived in [docs/design.md](design.md).
