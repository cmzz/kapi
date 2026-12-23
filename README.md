<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi

**Give coding agents a goal. Make them prove it is done.**

Kapi is an open-source harness for AI coding agents. It reviews the spec before code gets written, runs agents in isolated Git worktrees, verifies every commit on a clean checkout, and only keeps learned skills that survive an A/B/C trial.

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="docs/release-1.0.1.md"><img src="https://img.shields.io/badge/version-1.0.1-2563eb" alt="Version"></a>
  <a href="#first-class-orca-support"><img src="https://img.shields.io/badge/Orca-full%20support-0ea5e9" alt="Orca Support"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#try-it-in-60-seconds">60s Demo</a> &nbsp;&nbsp;
  <a href="#first-class-orca-support">Orca Support</a> &nbsp;&nbsp;
  <a href="#auto-detected-environments">6 Environments</a> &nbsp;&nbsp;
  <a href="#nested-dual-loop-and-seven-stages">Architecture</a> &nbsp;&nbsp;
  <a href="#self-evolution-with-control-groups">Self-Evolution</a> &nbsp;&nbsp;
  <a href="README.zh-CN.md">中文</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi nested dual-loop architecture, seven-stage durable lifecycle, and evidence-gated self-evolution" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>Nested dual loop</b><br>
      <sub>Kapi runs the 7-stage outer control plane; your coding agent runs its native inner loop in an isolated worktree.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Full Orca support</b><br>
      <sub>Run Claude, Codex, MiMo, or OpenCode in parallel worktrees behind a serial merge queue.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>7-stage durable state</b><br>
      <sub>SQLite goal store, crash recovery across three fault points, and hard or soft dollar ledgers.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>A/B/C self-evolution</b><br>
      <sub>Draft paired SKILL.md and tool.json checkers; promote only what beats an equal-length control.</sub>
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
| **Runaway spend** | Loops burn tokens until rate-limited | No pre-dispatch accounting | Budget is reserved before dispatch and settled from native usage streams. Unknown cost settles at the reservation and never counts as free. |
| **Superstitious learning** | Dumps raw logs into prompts and hopes | Unchecked memory causes drift | Opt-in learning drafts `SKILL.md` + `tool.json` only from verified outcomes, then gates promotion on A/B/C trials and canary rollouts. |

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
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`, `/kapi-run`, `/kapi-spec`, `/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`, `$kapi:kapi-run`, `$kapi:kapi-spec` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` skill |
| **Kimi Code** | `/plugins` -> select `plugins/kapi` | `kapi-goal`, `kapi-run`, `kapi-spec` |
| **Orca** | `kapi goal create --host orca --runtime orca --budget-policy soft ...` | Multi-harness workspace and `kapi goal attach --host orca` |

<details>
<summary><b>CLI protocol walkthrough (preview, digest confirm, start, daemon)</b></summary>

Every goal commitment, budget change, and executor switch is pinned by a digest before execution. Paid CLI agents (such as `codex` or `claude`) cannot guarantee a provider-side billing ceiling ahead of time, so they require explicit `--budget-policy soft` confirmation:

```bash
kapi router list

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek --budget-policy soft \
  --total-budget-usd 10 --daily-budget-usd 2 --preview

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek --budget-policy soft \
  --total-budget-usd 10 --daily-budget-usd 2 --expect-digest "$DIGEST"

kapi goal add-task --host cli --goal-id "$GOAL_ID" --task-key export \
  --subject "Implement CSV export" --description "RFC 4180 escaping in src/export"
kapi goal start --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
kapi daemon run --goal-id "$GOAL_ID"

kapi goal digest --host cli --goal-id "$GOAL_ID" --format markdown
kapi goal dashboard
```

</details>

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
| **1** | **Orca orchestration terminal** (also detects nested `inner_host`, e.g. Claude/Codex inside Orca) | `ORCA_TERMINAL_HANDLE` + local `orca` / `orca-dev` / `orca-ide` CLI on `PATH` | `--runtime orca`: per-task heterogeneous routing (Claude, Codex, MiMo, OpenCode, etc.), disjoint `write_scopes` parallelism, v3 serial merge queue, structured messaging, decision-gate mirroring, and `attach` takeover (requires explicit `--budget-policy soft`) | Phase 3 multi-repo Goal Manifest and remote `--on <server>` cluster dispatch |
| **2** | **Antigravity (AGY)** | `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_SESSION_ID` / `ANTIGRAVITY_AGENT` / `AGY_*` | `--host agy --runtime local`: interactive preview, strict `--revision` approval gates, independent daemon execution and verification (never enables `automatic_swarm` silently) | AGY Native Swarm backend: opt-in bridge from Kapi DAG/budget/oracle to AGY `/swarm` boards |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | `--host claude --runtime local`: hooks into approval gates; when nested inside Orca, detects `detected_host=orca, inner_host=claude` and recommends `--runtime orca` | Controlled Claude subagent teams (bounded generation or read-only exploration, never self-review) |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | `--host codex --runtime local`: native Codex subprocess + JSONL event-stream parsing (`cli_events.py`); also runs as coordinator or worker inside Orca | Remote / sandboxed Codex runner backend |
| **5** | **Kimi CLI** | `KIMI_CLI` / `KIMI_SESSION_ID` | `--host kimi --runtime local`: Kapi scheduling and verification paired with Kimi host approvals | Future Kimi multi-agent protocol integration |
| **6** | **Plain terminal / CI / desktop (`cli`)** | No host signal present | Two shipped paths: `--runtime local` (strict `hard` budget cap for HTTP APIs / local models) and `handoff` / `t3` (desktop handoff for ZCode or T3 Code thread recovery) | Headless CI and scheduled daemon sweeps (`kapi daemon run`) |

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
3. **Dispatch**: Reserve budget in SQLite and spawn the inner-loop agent inside an isolated Git worktree.
4. **Settle**: Seal worktree edits into a candidate commit and settle actual worker usage against the reservation (always settles on pass or fail; unknown cost never counts as free).
5. **Verify**: Run the independent oracle on a clean checkout (plus optional cross-vendor model review). Protected-path edits, Python test deletion/skipping (`test_tampering.py`), scope violations, or stale receipts fail closed, log a `falsified_route`, and bounce back to Stage 3 (or trigger replanning/escalation when retries exhaust).
6. **Deliver**: Promote only verified commits with matching receipts via `ff-only CAS`. Kapi never pushes or merges behind your back.
7. **Evolve *(opt-in)***: Record verified outcomes into project-private memory, draft paired `SKILL.md` + `tool.json` checkers, run A/B/C controlled trials, and roll out winners via `shadow -> canary -> active` back into future `Plan` / `Dispatch` cycles.

---

## Bring any agent harness

Kapi includes **20 built-in executor profiles** across coding CLIs, desktop runtimes, direct model APIs, and local inference, supporting cost-tiered cross-vendor isolation (enforced in code for Classic `/kapi-run` and Orca routing so cheap models execute while independent stronger vendors verify).

| Category | Built-in profiles (`kapi router list`) |
| --- | --- |
| **Coding agent CLIs** | `claude` (`cc`), `codex`, `opencode`, `agy`, `qwen-code`, `kimi-code`, `qoder`, `aider`, `dsh` |
| **Managed and desktop runtimes** | `t3code`, `zcode` *(plus `--runtime orca` to orchestrate any CLI harness in parallel)* |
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

## Self-evolution with control groups

Most self-improving agent setups append raw transcripts to a prompt and call it learning. Kapi takes a stricter position: **nothing enters dispatch until controlled trials show it helps.**

`Remember + Improve` (`kapi learn`, opt-in and off by default):
1. **Remember**: Every finished goal leaves project-private structured memory (goal, path, failed attempts, verified fix, oracle evidence, spend). Untrusted logs never enter skill text.
2. **Synthesize**: When independent verified tasks back the same pattern, Kapi drafts a paired `SKILL.md` and deterministic `tool.json` checker.
3. **A/B/C evaluation (`kapi learn evaluate`)**: Runs baseline vs. baseline + skill vs. baseline + equal-length irrelevant text on the same model and budget to filter out placebo effects.
4. **Staged rollout (`kapi learn rollout`)**: Winners advance through `shadow -> canary (10% / 25% / 50%) -> active` and demote automatically on regression or source revocation.

> **Honest status**: Our first real-world trial showed no measurable gain yet. Whether teams running Kapi over months get measurably faster, cheaper, and steadier is a question we are testing with public, reproducible evidence. See [docs/learning.md](docs/learning.md) and [docs/skill-trial.md](docs/skill-trial.md).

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
| **Dual review loops (spec + code)** | Stable | `/kapi-spec` blind-rubric review + `/kapi-goal` and `/kapi-run` code verification |
| **Seven-stage durable goals, crash recovery, oracle, ledger** | Stable | SQLite single-writer daemon, 3-fault-point recovery, SHA-pinned anti-tampering (Stage 7 Evolve is opt-in) |
| **Orca multi-harness parallelism and v3 merge queue** | Ready | Per-task routing, disjoint-scope parallelism, serial rebase/oracle queue, session attach |
| **6-environment auto-detection and 20 built-in profiles** | Stable | Read-only `kapi goal env` probe; validate live crash recovery per executor |
| **Version series and hold-out challenge** | Stable | Cross-change continuity and non-destructive re-verification |
| **Remember + Improve (A/B/C self-evolution)** | Opt-in | Off by default; A/B/C and canary pipeline built; real-world gain under evaluation |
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
| Releases and roadmap | [docs/release-1.0.1.md](docs/release-1.0.1.md) · [docs/roadmap.md](docs/roadmap.md) |

## Development

```bash
uv sync --locked
uv run pytest -q
bash scripts/check-doc-refs.sh
```

Behaviour changes go through OpenSpec (`openspec/changes/`) and ship with isolated tests (`tmp_path` + fake subprocesses). See [CONTRIBUTING.md](CONTRIBUTING.md).

## Acknowledgements and license

Kapi started from [winewei/agent-spine](https://github.com/winewei/agent-spine) and has evolved independently since. [MIT](LICENSE).
