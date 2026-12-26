<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi

**Give coding agents a goal. Make them prove it is done.**

Kapi is an open-source **zero-trust Meta-Harness** for AI coding agents. It delegates inner-loop coding completely to native clients (Antigravity, Codex, Claude Code, Orca, T3Code, MiniMax Code), while owning the outer engineering quality plane: blind-rubric spec review, isolated Git worktrees, clean-checkout independent oracles, serial merge queues, a federated human decision hub, and a 0-token deterministic check ratchet.

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/cmzz/kapi/releases/tag/v2.0.0"><img src="https://img.shields.io/badge/version-2.0.0-2563eb" alt="Version"></a>
  <a href="#first-class-orca-support"><img src="https://img.shields.io/badge/Orca-full%20support-0ea5e9" alt="Orca Support"></a>
  <a href="#dual-mode-execution-host-native-subagents--24x7-always-on"><img src="https://img.shields.io/badge/Always--On-0%20external%20deps-0f766e" alt="Always-On 0 Deps"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#try-it-in-60-seconds">60s Demo</a> &nbsp;&nbsp;
  <a href="#dual-mode-execution-host-native-subagents--24x7-always-on">Dual-Mode &amp; Mobile</a> &nbsp;&nbsp;
  <a href="#first-class-orca-support">Orca Support</a> &nbsp;&nbsp;
  <a href="#auto-detected-environments">6 Environments</a> &nbsp;&nbsp;
  <a href="#nested-dual-loop-and-seven-stages">Architecture</a> &nbsp;&nbsp;
  <a href="#deterministic-check-ratchet">Check Ratchet</a> &nbsp;&nbsp;
  <a href="README.zh-CN.md">中文</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi nested dual-loop architecture, seven-stage durable lifecycle, and evidence-gated self-evolution" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>Dual-mode execution</b><br>
      <sub>Drive native subagent/swarm cards in AGY, Codex &amp; Claude Code (<code>kapi task</code>), or run 24×7 headless on Mac Mini with Mobile Mission Control.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Full Orca &amp; multi-repo</b><br>
      <sub>Run Claude, Codex, AGY, or OpenCode in parallel worktrees behind a serial merge queue, or coordinate multi-repo workspaces via <code>kapi workspace</code>.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Zero-Trust + scratch freedom</b><br>
      <sub>Out-of-repo <code>$KAPI_SCRATCH_DIR</code> + localhost probes auto-destroyed before independent Oracle; track-only <code>observe</code> budget by default.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>6 Native Clients &amp; 7 Patterns</b><br>
      <sub>First-class adapters for AGY, Codex, Claude Code, Orca, T3Code &amp; MiniMax Code (<code>mcode</code>), plus Warm Retry, Git Checkpoints &amp; 0-token <code>kapi checks</code>.</sub>
    </td>
  </tr>
</table>

</div>

---

## The problem Kapi solves

Coding agents write diffs fast. They are bad at owning a delivery from start to finish.

| What breaks | Bare coding agent | Typical multi-agent wrapper | Kapi |
| --- | --- | --- | --- |
| **Self-grading** | Edits or skips failing tests, then prints `"Done!"` | Another prompt replies `"LGTM"` | Generation and verification stay separate. Protected paths are SHA-pinned, Python test tampering is blocked, and an independent oracle runs on a clean checkout. |
| **Vague requirements** | Starts editing files from an ambiguous prompt | Chains prompts with no spec gate | A dedicated spec loop (`/kapi-spec`) validates OpenSpec artifacts and runs independent semantic review before coding begins. |
| **Lost state** | Close the terminal or switch tools and the task dies | In-memory graph vanishes on crash | One SQLite store holds goals, tasks, leases, budgets, and receipts. A single-writer daemon resumes across restarts and host switches. |
| **Parallel collisions** | Manual branch juggling | Concurrent edits overwrite each other | Disjoint `write_scopes` run in parallel worktrees. Candidates serialize through rebase, oracle re-verification, and fast-forward CAS promotion; conflicts get evicted. |
| **Runaway spend vs. coding plans** | Loops burn tokens or die with no record | No pre-dispatch accounting | Three budget modes: **`observe`** (default for `from-spec` & `workspace` — records every token/USD without blocking coding-plan subscriptions), **`soft`** (post-run settlement), and **`hard`** (strict pre-dispatch cap). |
| **Superstitious learning** | Dumps raw logs into prompts and hopes | Unchecked memory causes drift | **Project Check Ratchet (`kapi checks`)** turns every review finding into a 0-token Red-Before-Green mechanical check; **Working-State Constraints (`kapi goal constrain`)** tail-injects `<= 500`-token rules without busting KV Prefix Cache. |

Kapi is not another coding agent. It sits around the agents you already run: Claude Code, Codex, OpenCode, Antigravity, Kimi Code, Qwen Code, Aider, Ollama, and Orca.

---

## Try it in 60 seconds

No API keys. No model spend. Run the local demo to watch Kapi catch two real cheating attempts (tampering with `judge.py`, then deleting a failing test) in isolated Git worktrees, reject both, and deliver an honest fix with a settled ledger:

```bash
git clone https://github.com/cmzz/kapi.git && cd kapi
uv run python examples/quickstart/run_demo.py
```

<div align="center">
<img src="docs/assets/quickstart-verify-demo.gif" alt="Zero-credential anti-tampering demo terminal output" width="860">
</div>

Add `--keep` to keep the SQLite database and open the local **Mission Control** UI (`kapi goal --db <path> dashboard`).

### Install (Agent-first or CLI)

**Option A — Let your Agent install & wire it up** (paste into Claude Code, Codex, Antigravity, Kimi Code, or Orca):

```text
Install Kapi from https://github.com/cmzz/kapi (run scripts/install.sh or follow INSTALL.md), register the plugin for my current host, then run `kapi doctor` and `kapi goal env` to confirm readiness.
```

**Option B — One-line auto-installer** (installs the `kapi` CLI and auto-registers detected host plugins):

```bash
curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
```

**Option C — CLI only via `uv`** (Python 3.11+, Git, and [uv](https://docs.astral.sh/uv/)):

```bash
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version
kapi doctor
kapi goal env
```

### Use it inside your agent

Every host talks to the same CLI and SQLite store. You can start a goal in Claude Code, check receipts in Codex, or hand parallel work to Orca.

| Host | Install | Entry points |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`, `/kapi-spec`, `/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`, `$kapi:kapi-spec`, `$kapi:kapi-analyze` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` skill + Host-Native `kapi task` subagents |
| **Kimi Code** | `/plugins` -> select `plugins/kapi` | `kapi-goal`, `kapi-spec`, `kapi-analyze` |
| **Orca** | `kapi goal from-spec --change <id> --yes` (auto-activates `orca` + `observe`) | Multi-harness workspace and `kapi goal attach --host orca` |
| **Mobile / Mac Mini** | `kapi serve --bind <Tailscale_IP> --port 8765 --init-token` | Authenticated Mobile Control Plane + `kapi service install` |

<details>
<summary><b>Zero-friction <code>from-spec</code>, <code>workspace</code>, and low-level CLI walkthrough</b></summary>

**Recommended — single-command OpenSpec launcher** (compiles `tasks.md` DAG, locks `.kapi/verify.toml` or auto-detected checks with SHA-256, defaults to track-only `--budget-policy observe` so coding-plan subscriptions are never blocked):

```bash
# Single repo: preview then launch
kapi goal from-spec --change add-export
kapi goal from-spec --change add-export --yes

# Multi-repo virtual workspace (non-Git parent folder with multiple repos)
kapi workspace init
kapi workspace goal --change add-export --yes
kapi workspace verify --ws-goal-id "$WS_GOAL_ID"

# Unblock any legacy paused_budget goal immediately by switching to track-only observe
kapi goal resume --goal-id "$GOAL_ID" --budget-policy observe
```

**Low-level explicit `goal create` protocol** (when passing a custom oracle or explicit `--budget-policy hard|soft`):

```bash
kapi router list

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier claude --budget-policy observe --preview

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier claude --budget-policy observe --expect-digest "$DIGEST"

kapi goal add-task --host cli --goal-id "$GOAL_ID" --task-key export \
  --subject "Implement CSV export" --description "RFC 4180 escaping in src/export"
kapi goal start --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
kapi daemon run --goal-id "$GOAL_ID" --exit-on-block

kapi goal digest --host cli --goal-id "$GOAL_ID" --format markdown
kapi goal dashboard
```

</details>

---

## Dual-mode execution: Host-Native Subagents & 24×7 Always-On

Kapi `v1.3.x` solves both interactive visibility and lid-close continuity with **zero new external dependencies** (pure Python stdlib + SQLite WAL):

### Mode 1 — Host-Native Subagent / Swarm Driver (interactive chat sessions)
Running a blocking `kapi daemon run` inside Antigravity, Codex, or Claude Code collapses all parallel work into one opaque `1 background command` row. With Kapi's **control-inversion driver**, your host coordinator drives native subagent/swarm cards directly in the UI while Kapi retains 100% Zero-Trust authority:

```bash
# 1. Inspect DAG-ready tasks with disjoint write_scopes
kapi task next --goal-id "$GOAL_ID"

# 2. Atomically reserve lease, create isolated worktree + $KAPI_SCRATCH_DIR + read-only .kapi-spec/
kapi task checkout --goal-id "$GOAL_ID" --host agy

# 3. Dispatch the returned subagent_prompt via your host's native subagent/swarm tool
#    (AGY invoke_subagent/swarm, Codex subagents, Claude Code Agent Teams)

# 4. Seal candidate, destroy scratch, run independent Oracle + cross-vendor review + serial Merge Queue
kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"
# Optional: kapi task heartbeat ... / kapi task abort ...
```

### Mode 2 — Zero-Dep Always-On Mac Mini, Federated Decision Hub & Ultra-Thin MCP (`v1.5.0`)
Leave overnight or multi-day goals running across your laptop, Orca, Antigravity, and remote Mac Mini/VPS nodes — and handle **every** human decision from one unified pane without tab-switching:

- **Federated Human Decision Hub (`kapi hub` / `kapi inbox`)**: Aggregates all explicit local stores (`~/.kapi/hub.toml`, auto-filtering ephemeral `/tmp` / `pytest-` paths) plus remote nodes (`~/.kapi/nodes.toml`) into a single `NEEDS YOU` / `DELIVERED` / `RUNNING` view. Enforces **Federated Reads, Owner-Routed CAS Writes** (`expected_revision` + `facts_digest` + SQLite-transactional `command_digest` idempotency, Fail-Closed `remote_node_offline` with zero split-brain).
- **True Local Async Parallelism & Hot-Path Speed (`v1.5.0`)**: `kapi daemon run` defaults to a bounded async `ThreadPoolExecutor` (`--max-goal-workers 4`, `--sync` fallback) with fair least-loaded cross-goal admission, `Condition` immediate completion wake-ups, async startup reconciliation, and an independent Outbox notification pump with selective interruption (`immediate` / `digest` / `silent`). `from-spec` defaults to `verifier_review="final"` (deterministic Oracle per task, single cross-vendor LLM review at final acceptance), worker prompts keep an immutable prefix-cache-first layout, and optional self-evolution hooks are off the hot path by default (`KAPI_ENABLE_SELF_EVOLUTION=1` to opt in).
- **Ultra-Thin Stdio MCP Bridge (`kapi mcp`)**: Pure-stdlib JSON-RPC 2.0 MCP server exposing **exactly 5** low-tax read/propose tools (`kapi_inbox_list`, `kapi_decision_inspect`, `kapi_goal_status`, `kapi_task_next`, `kapi_task_submit`) with `<= 12k` char head+tail truncation and **zero** silent approval tools (approvals stay strictly human-executed in `kapi hub` or `kapi inbox decide`).
- **Kapi `v2.0.0` Meta-Harness Pivot & Permanent 41% Slimming**: Permanently retired legacy single-terminal loops, built-in HTTP coding loops, `series`, and speculative A/B/C self-evolution (`101.7k -> 59.9k` LOC, permanently guarded by `R-KAPI-4`). Ships **6 first-class native coding clients** (`antigravity`, `codex`, `claude`, `orca`, `t3`, `mcode`), **7 cross-validated Meta-Harness patterns** (passive versioned `kapi router probe`, Warm Retry 9-field gate + cold-start control group, pure-stdlib ACP stdio & Codex App-Server JSON-RPC transports, structured `usage_limit` account-quota auto-recovery, interruptible TurnLifecycle + priority outbox lanes, attempt-level hidden Git checkpoints `refs/kapi/checkpoints/...`, and RunawayGuard), plus the **MiniMax T1 Control Plane** (task-scoped local blocking so sibling DAG branches never freeze, `<= 500`-token `kapi goal constrain` tail-injected ledger, CAS-protected `kapi hub` Shared DAG Workbench, single-snapshot incremental `kapi goal digest --since`, and `kapi bench run`).
- **Field Reliability & Diagnostics (`v1.5.1`)**: Structured cross-vendor review `blocking_findings` (`file:line` + `issue` + `fix`) surfaced across `kapi task submit`, `kapi goal show`, `kapi goal digest`, `kapi mcp`, and retry prompts; zero false `stagnation_limit` stops on multi-task `command_gate` goals; lossless `host_native` lease reclaim + WIP `.patch` archival on abort/expiry; `from-spec` preflight warnings for container/Oracle mismatches (`infra-oracle-gap`), plus `depends_on: none` and `--no-section-barriers` to unlock cross-section parallel waves.
- **Authenticated Mobile Control Plane (`kapi serve`) & Always-On Service (`kapi service`)**: Zero-CDN mobile-first web UI + JSON API with constant-time Bearer auth, `X-Kapi-Action: 1` CSRF guard, strict loopback/RFC1918/Tailscale bind validation, transactional Outbox notifications (`ntfy` / Lark / generic HMAC webhook), `DaemonLock`, and secret-free macOS `launchd` / `systemd` deployment.

```bash
kapi hub --bind 127.0.0.1 --port 8765 --init-token --all-nodes
kapi inbox --all-nodes
kapi mcp
kapi serve --bind <Tailscale_IP> --port 8765 --init-token
kapi notify test && kapi notify status
kapi service install --label main --bind <Tailscale_IP> --port 8765
```

---

## First-class Orca support

Using **Orca**? Kapi treats Orca as a first-class host and async multi-harness execution runtime (`--host orca --runtime orca`). Kapi keeps the brain, SQLite truth, budget ledger, and independent judge; Orca runs the live multi-agent workspace. See the [Orca Runtime Spec](openspec/changes/orca-runtime/proposal.md).

<div align="center">
<img src="docs/assets/orca-parallel-merge-queue.gif" alt="Orca heterogeneous multi-harness parallel execution and v3 serial merge queue" width="920">
</div>

- **Per-task harness routing**: Assign different harnesses per task (`goal add-task --generator claude|codex|mimo`) while enforcing cross-vendor verification, budget policy, adapter compatibility, and cost tiering (`Transport ⊥ Vendor`).
- **Safe single-repo parallelism**: When concurrent tasks have strictly disjoint normalized `write_scopes`, Kapi dispatches parallel isolated worktrees up to `--max-concurrency N` with joint budget reservation.
- **v3 serial merge queue**: Finished candidates serialize through isolated rebase onto `goal_branch`, scope and protected-path re-checks, independent oracle re-verification, and fast-forward CAS promotion. Conflicts or post-rebase regressions are evicted without touching `goal_branch`.
- **Crash recovery and session attach**: Pre-dispatch `request_id` persistence prevents duplicate spawns after crashes. If your Orca terminal disconnects, Kapi pauses cleanly in `awaiting_coordinator` and resumes from a new session via `kapi goal attach --host orca`.
- **Structured messaging and gate mirroring**: Workers exchange only structured contract references, SHAs, and evidence paths (`send`, `poll`, `reply`). Human approvals mirror Kapi `human_approvals` with strict `--revision` checks.

---

## Auto-detected environments

Run `kapi goal env` in any terminal. Kapi probes read-only host signals without writing state or echoing secret values, then matches the right runtime path (extensible via `src/kapi/v3/external_backend.py`):

| Priority | Environment | Read-only detection signals | Shipped adaptation | Planned backend extension |
| --- | --- | --- | --- | --- |
| **1** | **Orca orchestration terminal** (also detects nested `inner_host`, e.g. Claude/Codex inside Orca) | `ORCA_TERMINAL_HANDLE` + local `orca` / `orca-dev` / `orca-ide` CLI on `PATH` | `--runtime orca`: auto-activated in `from-spec` with `budget_policy=observe` and `max_concurrency=2`; per-task heterogeneous routing, disjoint `write_scopes` parallelism, v3 serial merge queue, structured messaging, decision-gate mirroring, and `attach` takeover | Remote `--on <server>` cluster dispatch |
| **2** | **Antigravity (AGY)** | `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_SESSION_ID` / `ANTIGRAVITY_AGENT` / `AGY_*` | **Host-Native Subagent/Swarm Driver (`kapi task`)** for live parallel subagent cards in AGY UI + `--host agy --runtime local` daemon fallback with strict `--revision` approval gates | Deeper board telemetry sync |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | **Host-Native Subagent Driver (`kapi task`)** for Claude Code `Agent` / Agent Teams + `--host claude --runtime local`; nested inside Orca auto-activates `--runtime orca` | Cross-machine worker lease pool (Tier 2) |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | **Host-Native Subagent Driver (`kapi task`)** + native Codex subprocess with JSONL stream parsing, `codex 0.179+` compatibility, and Verifier L2 empirical sandbox (`KAPI_VERIFIER_EMPIRICAL=1`) | Remote / sandboxed Codex runner backend |
| **5** | **Kimi CLI** | `KIMI_CLI` / `KIMI_SESSION_ID` | `--host kimi --runtime local`: Kapi scheduling and verification paired with Kimi host approvals | Future Kimi multi-agent protocol integration |
| **6** | **Plain terminal / Mac Mini / CI (`cli`, `mobile`)** | No host signal present | `--runtime local` (`observe`, `soft`, or strict `hard` caps), **Always-On `kapi serve` + `kapi service` (`launchd`/`systemd`)** with Mobile Control Plane, and `handoff` / `t3` desktop recovery | On-demand Tier 2 cross-machine leases |

---

## Nested dual loop and seven stages

Kapi separates the **outer delivery control plane** from the **inner coding runtime** so neither side does the other's job:

### Outer loop (Kapi) wraps inner loop (your coding agent)
- **Outer loop (Kapi 7-stage control plane)**: Owns SQLite state, budget reservations, candidate sealing, protected-path tamper checks, clean-checkout Independent Oracle verification, cross-vendor tool-free review, version series, and optional A/B/C self-evolution. Kapi intentionally does **not** rebuild inner-loop context compaction, LSP, or patch/shell loops.
- **Inner loop (external coding agents)**: Nested inside Stage 3 (`Dispatch`). Claude Code, Codex, OpenCode, Kimi Code, Qwen Code, Aider, or parallel Orca workers run their own native edit/shell/compaction loops inside an isolated Git worktree and `write_scope`, then hand back edits for Kapi to seal and judge independently.
- **Pre-commit spec gate (`/kapi-spec`)**: `kapi-spec-writer` drafts OpenSpec artifacts under a **blind rubric**, validated through `openspec validate --strict`, a deterministic gate, and cross-vendor semantic review before entering Stage 1 (`Commit`).

### Seven-stage outer lifecycle
1. **Commit**: Preview and digest-pin base commit, OpenSpec scenarios, write scopes, oracle, executors, and budget.
2. **Plan**: Register DAG tasks with stable keys (plus optional per-task harness routing) and start atomically.
3. **Dispatch**: Reserve ledger state in SQLite, provision an isolated Git worktree plus an out-of-repo **`$KAPI_SCRATCH_DIR`** (with `localhost` loopback for temporary proxies/E2E probes), and spawn either the inner-loop agent or a host-native subagent. Auth/quota 0-token crashes trip an immediate circuit-breaker (`needs_human`) without burning retries.
4. **Settle**: Destroy `$KAPI_SCRATCH_DIR` fail-closed before judging, seal worktree edits into a candidate commit, and record actual worker token/USD spend (`observe` tracks without blocking; `soft`/`hard` enforce caps).
5. **Verify**: Run the independent oracle on a clean checkout (plus optional cross-vendor read-only sandbox review). Protected-path edits, unapproved test deletion/skipping (`test_tampering.py`; legitimate refactors use `Kapi-Test-Refactor: <reason>` for cross-vendor semantic adjudication), scope violations, or stale receipts fail closed, log a `falsified_route`, and bounce back to Stage 3 (or `amend-task` / replanning / escalation).
6. **Deliver**: Promote only verified commits with matching receipts via `ff-only CAS`. Kapi never pushes or merges behind your back.
7. **Evolve *(opt-in)***: Record verified outcomes into project-private memory, draft paired `SKILL.md` + `tool.json` checkers, run A/B/C controlled trials, and roll out winners via `shadow -> canary -> active` back into future `Plan` / `Dispatch` cycles.

---

## Bring any agent harness

Kapi includes **20+ built-in executor profiles** across coding CLIs, desktop runtimes, direct model APIs (tool-free review/planning only), and local inference, enforcing cross-vendor isolation (`Transport ⊥ Vendor`) across every goal and Orca run.

| Category | Built-in profiles (`kapi router list` / `kapi router probe`) |
| --- | --- |
| **First-class native coding clients** | `agy` (Antigravity), `codex`, `claude` (`cc`), `orca`, `t3code`, `mcode` (MiniMax Code) |
| **Additional coding agent CLIs** | `opencode`, `qwen-code`, `kimi-code`, `qoder`, `aider`, `dsh`, `zcode` |
| **Direct model APIs** | `deepseek`, `deepseek-r1`, `qwen`, `kimi`, `glm`, `minimax`, `mimo`, `gpt` (any OpenAI-compatible endpoint) |
| **Local inference** | `ollama` (zero-cost local hard-budget execution) |

Configure project defaults in `.kapi/v3-router.toml` (credentials are referenced by environment variable name only):

```toml
[goal]
generator = "codex"
verifier  = "deepseek"
daily_budget_usd = 2
total_budget_usd = 10

[changes.export]
oracle_cmd     = "python3 judge.py"
protected_path = ["judge.py"]
write_scope    = ["src/export"]
```

New CLI agents that speak a supported stream protocol plug in with `adapter = "cli"` and zero code changes.

---

## Deterministic Check Ratchet

*"Turn every correction into a check."* Instead of hoping an LLM remembers prose lessons or burning tokens on speculative self-evolution, Kapi v2.0 standardizes on **Project Check Ratchet (`kapi checks`)** and **Working-State Constraints (`kapi goal constrain`)**:

- **`kapi checks init`**: Scaffolds `.kapi/checks/manifest.toml` and `sgconfig.yml`.
- **`kapi checks prove`**: Runs **Red-Before-Green** falsification in an isolated detached worktree (blocks always-green checks, fake `ImportError`/`SyntaxError` reds, flakiness across repeated runs, and latency budget overruns) and emits a SHA-256 `prove-receipt.json`.
- **`kapi checks promote`**: Verifies receipt SHA-256 + cross-vendor review approval, then atomically appends the check and `protect_paths` into `.kapi/checks/manifest.toml` and `.kapi/verify.toml` via WAL journal rollback.
- **`kapi checks run` / `retire` / `audit`**: Runs all active checks at 0 token cost, enforces Check-Tampering Gate v2 against silent weakening, and audits rule health.
- **`kapi goal constrain add|close|list`**: Maintains a compact `<= 500`-token working-state constraint ledger tail-injected after the immutable prompt prefix (zero KV Prefix Cache invalidation) with CAS revision protection.
- **`kapi bench run`**: Runs the dual-speed Meta-Harness diagnostic slice (CLI startup latency, DAG scheduler, clean-checkout Oracle, constraints ledger, and permanent slimming invariants) in a single JSON report.

### Controlled collaboration probes (`kapi collaboration`)

To test whether multi-agent discussion beats solo work without hand-waving, `kapi collaboration` provides a read-only three-arm comparison protocol (`solo`, `relay`, `swarm`) under identical budgets, timeouts, and judging. Today it runs offline via `local-probe` plus offline event-stream auditing for `codex` and `agy`. See [docs/collaboration.md](docs/collaboration.md).

---

## Version series, challenge, and Mission Control

- **Version series (`--continue-from`)**: Continue the next OpenSpec change from a verified version; still-valid commitments carry forward and get re-verified on the new candidate.
- **Hold-out challenge (`kapi goal challenge`)**: Re-test past deliveries against newly discovered regression cases without rewriting original receipts.
- **Mission Control (`kapi goal dashboard`)**: Local web view of active goals, per-scenario evidence, attempts, budget ledger, and pending approvals.

<div align="center">
<img src="docs/assets/mission-control-dashboard.png" alt="Kapi Mission Control local dashboard" width="900">
</div>

---

## Capability status

| Area | Status | Notes |
| --- | --- | --- |
| **Dual review loops (spec + code) & `from-spec`** | Stable | `/kapi-spec` blind-rubric review + zero-friction `kapi goal from-spec` with `.kapi/verify.toml` & `observe` budget default |
| **Seven-stage durable goals, crash recovery, oracle, scratchpad** | Stable | SQLite single-writer daemon, 3-fault-point recovery, `$KAPI_SCRATCH_DIR` auto-destruction, auth circuit-breaker, `goal amend-task` |
| **Host-Native Subagent / Swarm Driver (`kapi task`)** | Stable | Live native 4-way parallel subagent cards in AGY, Codex, Claude Code & Orca (optimistic wildcard worktree concurrency + auto-archived `.patch` on reject) |
| **Cross-Node Remote Goals (`kapi node` / `kapi remote`)** | Stable | Submit Goals from laptop to Mac Mini/VPS over `orca_paired`, `ssh`, or `http`, close lid, and `kapi goal fetch` verified commits by exact SHA |
| **Always-On Control Plane (`kapi serve` / `service` / `notify`)** | Stable | Zero external deps; Mac Mini `launchd`/`systemd`, live background `SchedulerHeartbeat`, Transactional Outbox (`ntfy`/Lark/HMAC), Mobile Web UI |
| **Multi-repo virtual workspaces (`kapi workspace`)** | Stable | Coordinated per-repo v3 Goals + simultaneous read-only cross-repo contract verification & Composite Checkpoints |
| **Orca multi-harness parallelism and v3 merge queue** | Stable | Auto-activated in Orca terminals (`observe` + concurrency 2), disjoint-scope parallelism, serial rebase/oracle queue, session attach |
| **Project Check Ratchet (`kapi checks`)** | Stable | 0-token Red-Before-Green mechanical checks, WAL atomic promotion into `.kapi/verify.toml`, Check-Tampering Gate v2 |
| **6 Native Clients, 7 Patterns & MiniMax T1 Control Plane** | Stable (`v2.0.0`) | First-class AGY/Codex/Claude/Orca/T3Code/MiniMax Code adapters, Warm Retry, Git Checkpoints, task-local blocking, `<= 500`-token `goal constrain`, Shared DAG Workbench, and `kapi bench run` |
| **Read-only collaboration (`solo / relay / swarm`)** | Protocol | Offline `local-probe` and Codex/AGY event auditing; live multi-model dispatch gated on stop/billing proof |

---

## Documentation

| Topic | Link |
| --- | --- |
| 60s zero-credential demo | [examples/quickstart/README.md](examples/quickstart/README.md) |
| Architecture and dual-loop overview | [docs/architecture.md](docs/architecture.md) · [docs/principles.md](docs/principles.md) |
| Install, upgrade, and rollback | [INSTALL.md](INSTALL.md) · [INSTALL.zh-CN.md](INSTALL.zh-CN.md) |
| Host plugins and router setup | [plugins/kapi/README.md](plugins/kapi/README.md) · [kapi-goal](plugins/kapi/commands/kapi-goal.md) |
| Orca multi-harness runtime spec | [openspec/changes/orca-runtime/proposal.md](openspec/changes/orca-runtime/proposal.md) |
| Version series and challenge | [docs/series.md](docs/series.md) |
| Self-evolution and controlled trials | [docs/learning.md](docs/learning.md) · [docs/skill-trial.md](docs/skill-trial.md) |
| Collaboration probes (`solo/relay/swarm`) | [docs/collaboration.md](docs/collaboration.md) |
| Classic run workflow and CLI contract | [docs/usage.md](docs/usage.md) · [docs/cli.md](docs/cli.md) |
| Releases and roadmap | [GitHub Releases (v2.0.0)](https://github.com/cmzz/kapi/releases/tag/v2.0.0) · [docs/roadmap.md](docs/roadmap.md) |

## Development

```bash
uv sync --locked
uv run pytest -q
bash scripts/check-doc-refs.sh
```

Behaviour changes go through OpenSpec (`openspec/changes/`) and ship with isolated tests (`tmp_path` + fake subprocesses). See [CONTRIBUTING.md](CONTRIBUTING.md).

## Acknowledgements and license

Kapi started from [winewei/agent-spine](https://github.com/winewei/agent-spine) and has evolved independently since. [MIT](LICENSE).
