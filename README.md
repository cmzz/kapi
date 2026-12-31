<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi v3.6

**The Zero-Trust Verification, Convergence & Branch Lifecycle Kernel — with Evidence Integrity (Adjudicator v2 + Typed Test Receipts + Diff Secret Gate + SARIF/JSON Scanner Bridge), Tool × Model Orthogonality, Controlled E3 Probes, Opt-In Diff Mutation → Ratchet, Semantic Impact Graph & 36-Case `kapi bench verify`.**

Kapi is an open-source **zero-trust Meta-Harness & Verification Kernel** for AI coding agents. It delegates inner-loop coding completely to native clients (**Claude Code, Antigravity, Codex, Cursor, Orca, T3Code, MiniMax Code**) while compounding outer engineering truth across the entire branch lifecycle: **Tool × Model orthogonal routing** (just **2 subscriptions — e.g. AGY + Codex** — unlock full 3-vendor `google ⊥ openai ⊥ anthropic` Tier-B panels via `--review agy-claude` / `--review-model`, while retaining cheap workers like MiMo/DeepSeek/mcode for execution only), **Ratchet baseline preservation + typed test-execution evidence** (zero fake greens on 0-executed/all-skipped/vacuous tests), **Adjudicator v2 + always-on redacted diff secret gate + pure-stdlib SARIF 2.1.0 / Gitleaks / ast-grep / Squawk / Semgrep / golangci-lint scanner bridge**, **wired controlled E3 probes + opt-in `--mutate` / `kapi checks harden` diff mutation → Ratchet**, **Python AST & SCIP semantic impact graph**, and **36-case `kapi bench verify` calibration**.

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/cmzz/kapi/releases/tag/v3.6.3"><img src="https://img.shields.io/badge/version-3.6.3-2563eb" alt="Version"></a>
  <a href="#whats-new-in-v30-the-zero-trust-verification--convergence-kernel"><img src="https://img.shields.io/badge/Verification-E0--E4%20Heterogeneous%20Panel-dc2626" alt="E0-E4 Panel"></a>
  <a href="#how-kapi-collaborates-with-claude-code-antigravity--codex"><img src="https://img.shields.io/badge/Native%20Clients-7%20First--Class-0ea5e9" alt="7 Native Clients"></a>
  <a href="#dual-mode-execution-host-native-ui--24x7-control-plane"><img src="https://img.shields.io/badge/Always--On-0%20external%20deps-0f766e" alt="0 External Deps"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#whats-new-in-v36-evidence-integrity-tool--model-orthogonality-e3-probes-mutation--calibration">v3.6 Verification Kernel</a> &nbsp;&nbsp;
  <a href="#whats-new-in-v32--v33-branch-lifecycle--diff-triggered-sqlorm-packs">v3.2–v3.3 Lifecycle &amp; SQL</a> &nbsp;&nbsp;
  <a href="#how-kapi-collaborates-with-claude-code-antigravity--codex">Agent Collaboration</a> &nbsp;&nbsp;
  <a href="#whats-new-in-v20-the-meta-harness-pivot">v2.0 Architecture</a> &nbsp;&nbsp;
  <a href="#try-it-in-60-seconds">60s Demo</a> &nbsp;&nbsp;
  <a href="#dual-mode-execution-host-native-ui--24x7-control-plane">Dual-Mode &amp; Hub</a> &nbsp;&nbsp;
  <a href="README.zh-CN.md">中文</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi v2.0 Meta-Harness architecture: outer engineering quality plane wrapping native coding agents" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>Meta-Harness, not an agent</b><br>
      <sub>Zero inner coding loop. Rides the native protocols of Claude Code, Antigravity (AGY), Codex, Cursor, Orca, T3Code &amp; MiniMax Code (<code>mcode</code>).</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Native UI × Zero-Trust Oracle</b><br>
      <sub>Drive native parallel subagent/swarm cards via <code>kapi task</code>, backed by SHA-pinned protected paths, clean-checkout oracles &amp; serial Merge Queue.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Federated Hub &amp; T1 Control</b><br>
      <sub>One <code>kapi hub</code> / <code>kapi inbox</code> across all hosts &amp; Mac Mini, task-local blocking, <code>&lt;= 500</code>-token <code>kapi goal constrain</code>, and 5-tool <code>kapi mcp</code>.</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>42% Slimmer + 0-Token Ratchet</b><br>
      <sub>Permanently slimmed (<code>101.7k -&gt; 58.9k</code> LOC, enforced by <code>R-KAPI-4</code>), 7 battle-tested Meta-Harness patterns, <code>kapi checks</code> &amp; <code>kapi bench</code>.</sub>
    </td>
  </tr>
</table>

</div>

---

## How Kapi collaborates with Claude Code, Antigravity & Codex

Coding clients like **Claude Code**, **Antigravity (AGY)**, **Codex**, **Cursor**, **Orca**, **T3Code**, and **MiniMax Code** are evolving every week at the inner coding loop — code search, editing, shell debugging, context compaction, and live subagent UIs. Rebuilding those capabilities inside an orchestrator is a losing race.

**Kapi v2.0 makes a clean architectural cut**: it deletes its legacy single-terminal coding loop permanently and stands **one layer above** every coding client as the **outer engineering quality & delivery control plane**.

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ OUTER LAYER · Kapi v2.0 Meta-Harness (Engineering Quality & Truth Plane)   │
│                                                                            │
│  1. Contract Gate     /kapi-spec blind review · from-spec DAG · SHA locks  │
│  2. Isolation & Flow  Git worktrees · $KAPI_SCRATCH_DIR · task-local block │
│                       9-field Warm Retry · quota park · <=500t constraints │
│  3. Zero-Trust Judge  Clean-checkout Oracle · cross-vendor review · MQ CAS │
│  4. Unified Control   SQLite truth · kapi hub/inbox · 5-tool MCP · checks  │
└───────────────────────────────┬──────────────────────────▲─────────────────┘
     checkout worktree + prompt │                          │ sealed commit
     or native protocol dispatch│                          │ (scratch destroyed)
┌───────────────────────────────▼──────────────────────────┴─────────────────┐
│ INNER LAYER · Native Coding Clients (Speed, Creativity & Interactive UI)   │
│                                                                            │
│  Claude Code · Antigravity (AGY) · Codex · Cursor · Orca · T3Code · mcode  │
│  Code search/LSP · Patch/Edit · Shell debug · Context compaction · Swarm   │
└────────────────────────────────────────────────────────────────────────────┘
```

### Clear division of responsibilities

| Responsibility | Native Coding Client (Claude Code / AGY / Codex / Orca / mcode) | Kapi v2.0 Meta-Harness |
| --- | --- | --- |
| **Reading, editing & debugging code** | **Owns 100%** (native file tools, LSP, shell, context compaction) | Never touches source files or runs an inner coding loop |
| **Interactive subagent / swarm UI** | **Owns 100%** (native AGY subagent/swarm cards, Claude Agent Teams, Codex subagents, Orca panes) | Never hides parallel work behind an opaque wrapper when driven via `kapi task` |
| **Scratch probes & creative scaffolding** | **Freely builds** temporary HTTP proxies, E2E scripts, or repro harnesses inside `$KAPI_SCRATCH_DIR` | Provisions `$KAPI_SCRATCH_DIR` outside the repo and destroys it fail-closed before judging |
| **Spec gate & protected boundaries** | Authors specs under blind rubric (`/kapi-spec`) | Enforces `openspec validate --strict`, SHA-pinned `protected_paths`, and anti-tampering gates |
| **Independent grading & merge safety** | Never grades its own commit | Clean-checkout Oracle + cross-vendor read-only review + serial rebase/CAS Merge Queue |
| **Long-horizon state & resilience** | Ephemeral per-session memory | Durable SQLite WAL truth, crash recovery, task-local blocking, Warm Retry, quota auto-parking |
| **Human approvals & permanent guardrails** | Per-tab chat prompts | Unified `kapi hub` / `kapi inbox` across hosts & Mac Mini + 0-token `kapi checks` ratchet |

### Four ways they work together in practice

1. **End-to-End Fast-Track Lifecycle (`kapi pulse` -> `kapi start` -> `kapi gate` -> `kapi land`) — Daily Features & Fixes (`< 30 min`, Zero Cross-Session Amnesia)**
   Check live repo state across all sibling worktrees in 0 tokens, pull latest upstream before branching, code at 100% native speed, verify in one shot, and close cleanly without leaving orphan worktrees or stale branches:
   ```bash
   kapi pulse --format markdown                                 # 0-token live card: base lag, sibling worktrees, unmerged branches & gate receipts
   kapi start feat/my-feature                                   # fetch + --ff-only base sync + isolated sibling worktree
   kapi gate --auto-deps --review codex --author-vendor google  # clean-checkout Oracle + anti-tamper + cross-vendor panel
   kapi land                                                    # verify latest full-range gate receipt -> sync base -> merge -> clean worktree & branch (add --push to push)
   ```
   Kapi fails closed on dirty/diverged base branches, narrowed/shadowed gate receipts, pre-existing in-progress Git ops, ignored user files (like `.env`), merge conflicts (clean preservation-aware abort), and never pushes unless `--push` is explicitly passed.
2. **Control Inversion (`kapi task`) — Interactive Multi-Stream Sessions in Antigravity, Claude Code & Codex**
   Use `kapi goal from-spec --change <id> --batch-by-section --auto-deps --yes` to contract tightly-coupled checkboxes into macro hot-session tasks and skip heavy E2E checks during intermediate stage commits (`tier = "stage"` vs `tier = "final"` in `.kapi/verify.toml`), while your host drives native parallel subagent/swarm cards:
   - `kapi task next` shows DAG-ready tasks with disjoint `write_scopes`.
   - `kapi task checkout --host agy` atomically reserves a lease, provisions an isolated Git worktree + `$KAPI_SCRATCH_DIR` + read-only `.kapi-spec/`, and returns a lean worker prompt.
   - Your host runs its **own native subagents in parallel** — full native progress cards, tokens, and diffs in your UI.
   - `kapi task submit` destroys scratch fail-closed, runs the clean-checkout independent Oracle + cross-vendor review, and promotes via the serial Merge Queue.
3. **Outer-Driven Async Parallelism (`kapi daemon` / `--runtime orca` / `kapi serve`) — Overnight, lid-closed & multi-harness**
   When you close your laptop or want heterogeneous cross-vendor routing (e.g., Codex + Claude + `mcode` in parallel), Kapi drives the 7 native clients asynchronously via their native protocols (`--resume`, `--effort`, `--json-schema`, ACP, Codex App-Server, Orca CLI), parks automatically on account quota resets, isolates failures to individual tasks so sibling branches keep shipping, and routes human decisions to `kapi hub` / mobile notifications (`ntfy` / Lark / Webhook).
4. **Cross-Host Relay on One SQLite Truth**
   Start `/kapi-spec` in Claude Code → drive 4 parallel tasks with native cards in Antigravity via `kapi task` → hand the remaining overnight tasks to a Mac Mini (`kapi node`) or Orca → review and approve everything from one `kapi hub` pane. All hosts share the exact same SQLite state, `kapi goal constrain` ledger, and oracle receipts.

### When is it truly `1 + 1 > 2` (and when is it not)?

| Scenario | Verdict | Why |
| --- | :---: | --- |
| **Multi-file features, refactors, parallel DAG waves, multi-repo changes, overnight delivery** | **Strong `1 + 1 > 2`** | Combines your native agent's full coding speed with zero-trust clean-checkout grading, conflict-free worktree parallelism, cross-vendor bug catches, crash recovery, and 0-token permanent regression checks. |
| **5-minute one-off script, quick typo fix, or purely subjective UI sketching** | **Use bare agent directly** | Worktree isolation + clean-checkout Oracle adds unnecessary overhead when there is no real merge risk or automatable acceptance contract. |

---

## What's new in v3.6: Evidence Integrity, Tool × Model Orthogonality, E3 Probes, Mutation & Calibration

**Kapi v3.4 → v3.6** hardens every layer of Kapi's zero-trust verification kernel while keeping core runtime dependencies strictly at Python 3.11+ and `jsonschema>=4.0`:

### 1. Tool × Model Orthogonal Routing — 2 Subscriptions Unlock Full 3-Vendor Panels
- Built-in `agy-claude` profile (`cli_bin="agy"`, `model="claude-opus-5-5-high"`, canonical upstream `anthropic`) + flexible `kapi gate --review <profile> --review-model <model>`.
- Multi-model host CLIs (`agy`, `cursor`, `opencode`) allow genuinely orthogonal upstream model families (`google ⊥ anthropic`) on the same binary, while **strictly blocking** same-vendor models (`codex 6.3` vs `6.2`), single-vendor CLI model spoofing (`codex --review-model claude-*`), and unpinned `auto` models.
- Cheap/mid execution profiles (`mimo`, `deepseek`, `qwen`, `glm`, `kimi`, `mcode`, `ollama`, etc.) remain 100% available for `--worker` bulk execution and strictly forbidden from read-only verification.

| Authoring Setup | Primary + Secondary Verifier Panel | Distinct Upstream Vendors | Subscriptions Needed |
| --- | --- | --- | --- |
| **AGY** (`gemini-4-neon-high`, `google`) | **Codex** (`openai`) + **`agy-claude`** (`anthropic`) | `google` ⊥ `openai` ⊥ `anthropic` | **2** (AGY + Codex) |
| **Codex** (`gpt-6.3-astra`, `openai`) | **AGY** (`google`) + **`agy-claude`** (`anthropic`) | `openai` ⊥ `google` ⊥ `anthropic` | **2** (AGY + Codex) |
| **MiMo / DeepSeek / `mcode`** (`--worker`) | **Codex** (`openai`) + **Claude / `agy-claude`** (`anthropic`) | Cheap worker ⊥ 2 premium verifiers | 1–2 + cheap API |

### 2. Evidence Integrity (`v3.4`) — Zero Fake Greens, Adjudicator v2 & Unified Scanner Bridge
- **Ratchet Baseline Preservation**: Ratchet-only `.kapi/verify.toml` automatically composes with `.kapi/config.toml` or auto-detected primary test suites across `kapi gate`, `oracle_adapter`, and `from-spec` (set `replace_baseline = true` to explicitly opt out).
- **Typed Test-Execution Evidence (`test_evidence.py`)**: Pure-stdlib parsers for JUnit XML, `go test -json`, Jest/Vitest JSON, and `pytest`/`go test`/`cargo test`/`unittest` summaries block `exit 0` fake greens (`oracle_zero_tests_executed` on 0-collected / all-skipped / Go `[no tests to run]`) and fail closed on `uncovered_changed_tests` (unless `allow_uncovered_changed_tests = true`).
- **Hardened Anti-Tamper**: Detects vacuous brand-new tests (`pass`, `assert True`), trivialized constant assertions, and Rust `*_test.rs` / `tests/*.rs` tampering without false-positiving exception-based tests (`subprocess.run(..., check=True)`, `raise_for_status()`, `jsonschema.validate()`).
- **Adjudicator v2**: Strictly separates Relevance (`file_has_changed_symbol` / `in_changed_symbol_span`) from `E2` Corroboration; eliminates file-level, low-severity proximity, and same-vendor multi-lens `E2` inflation; skips `build_impact_map()` on `--review off` fast-path runs.
- **Always-On Redacted Diff Secret Gate + Unified SARIF 2.1.0 / JSON Scanner Bridge (`scanner_evidence.py`)**: Diff-scoped secret detection (`gitleaks` when installed + stdlib high-confidence fallback for AWS/Stripe/GitHub/Slack/GCP/PEM/Prod DB URIs) with strict pre-persistence redaction (`0` raw secrets in DB/logs/prompts). Declare optional `gitleaks`, `ast-grep`, `squawk`, `semgrep`, `golangci-lint`, or CI `sarif-file` entries in base-frozen `.kapi/verify.toml` (diff-scoped, static evidence capped at `E2`):

```toml
# Optional deterministic scanners in base-frozen .kapi/verify.toml
[[scanner]]
tool = "squawk"
required = false          # missing binary -> skipped_missing_binary (set true -> infra_blocked)

[[scanner]]
tool = "ast-grep"
config = "sgconfig.yml"
blocking_severities = ["critical", "high"]
```

### 3. Empirical Probes & Diff Mutation Deep Lane (`v3.5`)
- **Wired Controlled E3 Probes (`verification_runtime.py`, `review_panel.py`)**: Bare `rc == 0` probes never silently refute `critical` findings (`INCONCLUSIVE` without positive assertion proof), and checkout mutation fails closed even on timeout/`OSError`. With `--empirical`, Tier-B panels automatically run up to 2 bounded trusted test probes for disputed single-reviewer `high` findings.
- **Opt-In Diff-Scoped Mutation Testing → Ratchet (`mutation.py`, `kapi checks harden`)**: Never taxes default `kapi gate`. Invoke via `kapi gate --mutate sampled|full` or `kapi checks harden` using the built-in zero-dep Python AST diff-scoped mutator (with `PYTHONDONTWRITEBYTECODE=1`, detached worktree, symlink guard) or native `cargo-mutants --in-diff` / `gremlins` adapters — converting surviving mutants directly into `regression-test` Ratchet hardening candidates.

### 4. Semantic Impact Graph & 36-Case Offline Calibration (`v3.6`)
- **Semantic Impact Graph (`impact_map.py`)**: Exact Python AST `end_line` spans, same-file call resolution, import/alias verification, brace-balanced JS/TS/Go/Rust spans, optional `.kapi/scip.json` consumer, and complete multi-repo impact merging.
- **36-Case Verification Calibration Benchmark (`kapi bench verify`)**: 100% offline stdlib suite (works even in standalone `uv tool install` without `pytest`) measuring Precision, Recall, F1, False-Green Rate (`0.0`), Secret Leakage (`0`), and real warm `kapi gate` `p50`/`p95` latency in ~4 seconds.

```bash
# 2-subscription 3-vendor heterogeneous panel (AGY Gemini author -> Codex + AGY Claude panel)
kapi gate --review codex --panel heterogeneous --author-vendor google

# Explicit Tool x Model review + empirical E3 probes
kapi gate --review agy --review-model claude-sonnet-5-5-high --empirical --author-vendor openai

# Deep-lane diff mutation testing -> Ratchet hardening candidates
kapi gate --mutate sampled --mutant-budget 12
kapi checks harden --base main --mutant-budget 12

# 36-case offline calibration & latency benchmark
kapi bench verify
```

---

## What's new in v3.2 & v3.3: Branch Lifecycle & Diff-Triggered SQL/ORM Packs

- **`v3.2.0` Full Branch Lifecycle & Cross-Worktree Awareness**:
  - `kapi pulse --format markdown` / MCP `kapi_project_pulse`: 0-token cross-worktree situational briefing (freshness vs remote, sibling worktrees, unmerged branches, active OpenSpec changes, recent gate receipts).
  - `kapi start <branch>` (`fetch + --ff-only` fresh base + clean sibling worktree), `kapi land` (safe sync + merge + worktree & branch cleanup, never auto-pushes unless `--push`), `from-spec --sync-base`, and `gate` `base_behind_remote` freshness advisory.
- **`v3.3.0` Diff-Triggered Domain Review Packs & Base-Frozen Repo Focus**:
  - 0-token persistence/DDL/read-write sibling & ORM-test radar (`domain_signals.py`) with 0 extra tokens on non-SQL repos.
  - Built-in diff-triggered review packs (`read-write-parity`, `sql-rdbms`, `orm-tx-test`) + tamper-proof `base_sha`-frozen `.kapi/review-focus.md` & hardened `--focus-file`.
  - First-class `kapi spec` writer routing for `agy`, `cursor`, and `t3`.

---

## What's new in v3.1: Daily Driver Velocity & Agent Ergonomics

Built directly from self-hosting `Kapi v3.0` on Kapi itself, **Kapi v3.1.0** eliminates the last 4 daily-driver friction points so both humans and hot-session coding agents reach for `kapi gate` / `kapi converge` before hand-rolling `codex exec`:

- **Parallel Oracle + Cross-Vendor Review (Default ON, 2× Faster Wall-Clock)**: `kapi gate --review codex` now launches the clean-checkout Oracle (`verify_wt`) and OS-readonly cross-vendor/panel review (isolated detached clone) **concurrently**, returning both test failures and anchored P0/P1 findings in ONE wall-clock pass (`--sequential-review` to opt out).
- **Human & Agent-Readable Markdown Reports (`--format markdown`)**: Clean scannable tables for checks, 0-token impact maps, and `E0–E4` findings on both `kapi gate` and `kapi converge` (default stays strict single-line `--format json`).
- **Fast-Track Directed Audit (`--review-only` + `--focus` / `--focus-file`)**: Audit any repo (even without `.kapi/verify.toml`) with a targeted verification checklist while keeping anti-tamper, `impact_map`, and cross-vendor isolation active — permanently stamped `review_only=true, merge_eligible=false`.
- **Zero-Glue Built-In Fixer Presets (`kapi converge --fixer codex|claude|agy`)**: One command runs bounded verify → fix → re-verify in an isolated branch with fail-fast cross-vendor anti-self-review (no custom glue script needed).
- **`v3.1.1` Empirical Convergence & Diagnostics Hardening**:
  - **Same-File Remediation Convergence Brake**: Projects prior blocking line anchors across diff insertions/deletions (`--inter-hunk-context=0`), keeps `critical`, `security`, `contract-break`, `missing-requirement`, caller regressions, in-hunk regressions, and untouched prior anchors strictly blocking, while deferring speculative same-file micro-edges after repeated fix rounds (`same_file_untouched_hunk_deferred` / `convergence_cap_deferred`).
  - **Safe POSIX Inline `KEY=VAL` Prefix Support**: Handles `PYTHONPATH=backend pytest ...` cleanly across `verify_recipes`, `gate`, `ratchet`, and coverage detection while blocking dangerous loader/override env vars (`LD_*`, `DYLD_*`, `PATH`, `NODE_OPTIONS`, `KAPI_*`, path-escaping `PYTHONPATH`).
  - **Clean `dep_cache` Error Tails, Atomic Duplicate-Goal Hygiene & Rich Inbox Telemetry**: Combines `stdout+stderr` with Node `DeprecationWarning` filtering and line-by-line secret redaction; atomically supersedes untouched 0-attempt duplicate goals in `from-spec`; surfaces final-review blocking/escalation findings directly in `kapi inbox` and persists full timing/convergence metrics to `gate_sessions.db` and `gate.run` telemetry.
- **`v3.1.2` Verifier Resilience, Strictly Read-Only Inbox & Smart Panel Default**:
  - **Transient Verifier Self-Healing & Accurate Accounting**: Automatically retries transient network/routing errors once within a single shared monotonic deadline (never doubling hard `rc=124` timeouts, with `daemon` retaining single-reservation `max_transient_retries=0`), strips `ClaudeEngine` prompt echoes & `item.*` JSONL noise, redacts generic URL basic-auth credentials globally, records accurate `infra_blocked` + `review_duration_ms`, and prevents `kapi converge` from dispatching writable fixers on infra/review failures.
  - **Strictly Read-Only `kapi inbox` (`mode=ro`)**: Prevents read-only inbox scans from mutating historical `kapi-v3.db` mtimes, supports `0o555` non-writable directories safely via resolved-target `immutable=1`, tolerates missing historical `checkpoints` tables, and surfaces discovery errors in `node_health`.
  - **Smart `--panel auto` Default**: `kapi gate --review <engine>`, `kapi converge --review <engine>`, and MCP `kapi_gate_run` now default `panel` to `auto` when review is enabled (zero overhead on `low`/`medium` risk, automatic Tier-B heterogeneous panel on `high`-risk diffs; pass `--panel off` to opt out).

```bash
# Parallel Oracle + Cross-Vendor Panel with scannable Markdown report
kapi gate --review codex --panel auto --format markdown --author-vendor google

# Fast-track dirty-tree preflight audit with custom checklist (advisory_only, merge_eligible=false)
kapi gate --preflight --review-only --review codex --focus "Verify fail-closed paths & tenant checks" --format markdown

# One-command bounded convergence using built-in Claude fixer + Codex reviewer
kapi converge --fixer claude --review codex --panel auto --max-rounds 2 --format markdown
```

---

## What's new in v3.0: The Zero-Trust Verification & Convergence Kernel

**Kapi v3.0.0** ships all 5 structural pillars designed to surpass any standalone manual `Orca + Buro` or `AGY + Codex` workflow — combining deterministic static analysis, empirical L2 verification, risk-gated heterogeneous model panels, bounded convergence, and a compounding Defect-to-Ratchet flywheel (with zero new runtime dependencies and `DDL_31` untouched):

1. **Pillar 1 · 0-Token Attack-Surface Impact Map, Intent Brief & Anti-Tamper Parity (`impact_map.py`, `intent.py`, `gate.py`)**:
   - Sub-second AST + bounded `git grep` computes `changed_symbols`, 1-hop `caller_files`, `sibling_implementations`, and `fail_open_hazards` before any LLM spends a token — feeding both reviewer prompts AND caller-aware remediation scope (`remediation_caller_files`).
   - Authoritative `--intent` / `--intent-file` / `--spec` (loaded strictly from trusted `base_sha`) cleanly fenced from untrusted candidate commit messages.
   - Multi-language `auto-changed-tests` (Python `pytest`, JS/TS `vitest`/`jest`, Go `go test`), JS/TS & Go test-weakening detection (`.skip`/`.only`/`t.Skip`), `check_tampering` (`# noqa`/`eslint-disable`/manifest weakening), post-run `HEAD` immutability check, and truthful `coverage_receipt` (`planned` vs `executed` vs `skipped`).
2. **Pillar 2 · Shared Read-Only L2 Runtime & E0–E4 Evidence Adjudicator (`verification_runtime.py`, `adjudicator.py`)**:
   - `--empirical` wires read-only `.venv` `PYTHONPATH` / `node_modules` `NODE_PATH` into the isolated L2 verifier scratchpad (scrubbing secrets & isolating `$HOME`) with allow-listed `run_controlled_probe` (`CONFIRMED` `E3` vs `REFUTED` vs `INCONCLUSIVE`).
   - Structured `E0–E4` adjudicator prevents naive union-veto storms in multi-model panels: `REFUTED` probes override false-positive model blocks, cross-vendor proximity corroboration achieves `E2` consensus even when two models phrase the same bug differently, and uncorroborated single-model `E1` `high` claims downgrade cleanly while anchored `critical` findings always block.
3. **Pillar 3 · Stateful Gate Sessions, Non-Mutating `--preflight`, Opt-In `kapi mcp --gate`, Explicit `kapi converge` (`gate_session.py`, `convergence.py`)**:
   - Out-of-repo `~/.kapi/gate_sessions.db` tracks ancestry-verified finding lineage across commits (never dirties `git status`, strictly read-only `?mode=ro` queries), powering automatic remediation-aware delta review on repeat `kapi gate` runs.
   - `kapi gate --preflight` evaluates dirty trees via ephemeral isolated-index snapshots without touching `.git/index` or working tree — permanently stamped `merge_eligible=false`.
   - `kapi mcp --gate` adds opt-in `kapi_gate_run` (zero untrusted `test_cmd`) & `kapi_gate_status` while keeping the default MCP server at strictly 5 tools.
   - `kapi converge --fixer-cmd "..." --max-rounds 2` runs an explicit bounded verify → fix → re-verify loop in an isolated branch/worktree (never auto-merges, never mutates your current branch).
4. **Pillar 4 · Compounding Defect-to-Ratchet Flywheel (`ratchet.py`, `kapi checks draft`)**:
   - `kapi gate` automatically executes active `.kapi/checks/manifest.toml` invariants from trusted `base_sha` (even under custom `--test-cmd`) and locks `.kapi/checks/sgconfig.yml`.
   - `kapi checks draft` scaffolds Red-Before-Green provable invariant tests or `ast-grep` rules + fixtures directly from confirmed `(rejected_sha, fixed_sha)` gate lineage; `promote_check` enforces verdict, zero blocking/escalation, immutability, and `>= 12`-char commit binding.
5. **Pillar 5 · Risk-Gated Heterogeneous Cross-Model Review Panel & `AgyEngine` (`review_panel.py`, `engines.py`)**:
   - First-class read-only `AgyEngine` (`agy --mode plan --sandbox --json-schema --print`) joins `CodexEngine` and `ClaudeEngine` for 3-vendor orthogonality (`openai`, `anthropic`, `google`).
   - `kapi gate --review codex --panel auto` stays fast with 1 verifier on low/medium diffs and automatically escalates to 2 orthogonal upstream model families in parallel on high-risk diffs (`--panel heterogeneous` forces 2-vendor review fail-closed).

```bash
# One-shot Zero-Trust Gate with impact map, risk-gated heterogeneous panel & L2 empirical scratchpad
kapi gate --review codex --panel auto --empirical --author-vendor google

# Non-mutating advisory check on uncommitted work (never merge-eligible)
kapi gate --preflight --review codex

# Explicit bounded verify -> fix -> re-verify convergence in an isolated branch
kapi converge --fixer-cmd "./scripts/fix_from_packet.sh" --max-rounds 2 --review codex --panel auto

# Turn any caught gate defect into a permanent 0-token Red-Before-Green check
kapi checks draft --write
```

---

## What's new in v2.5: Convergence, Parity & Surpass Verifier Release

Built from empirical analysis of production goal databases and real security-audit feedback, **Kapi v2.5.0** eliminates sync-vs-parallel policy drift, solves Big-Bang final-review whack-a-mole, and upgrades `kapi gate` & `readonly_review` with native adversarial review superpowers:

- **Surpass Verifier & Oracle Coverage Guard (`kapi gate --review codex --deep`)**:
  - **Auto-Run Uncovered Changed Tests**: Automatically detects collectible changed/added test files omitted by narrowed `.kapi/verify.toml` commands (per language/runner family, respecting `cwd` and excluding `conftest.py`/helpers) and executes uncovered pytest files inside the clean detached checkout (`--no-auto-changed-tests` to opt out).
  - **Native Sibling-Invariant Sweep + Fail-Open Audit**: Every read-only review enforces scanning sibling classes/handlers/tools for identical security/revocation/fail-open defects in a single pass.
  - **Risk-Adaptive Reasoning Effort (`--review-effort auto|medium|high`)**: Automatically escalates Codex review to `high` when high-risk security, auth, revocation, storage, or migration files change.
  - **Parallel Dual-Lens Deep Review (`--deep`)**: Runs two isolated read-only lenses in parallel (`correctness` + `adversarial_security`) on the same OS-readonly checkout and merges findings fail-closed.
- **Remediation-Aware Cumulative Review & Progressive Checkpoints (`--verifier-review progressive`)**: Fingerprints structured findings, focuses remediation rounds on `prev_rejected..HEAD` + canonical prior blocking files (deferring untouched-file `high` churn while ALWAYS blocking any `critical` defect), and supports risk-based intermediate checkpoints recorded atomically upon verified finalization (`DDL_31` unchanged).
- **Sync/Parallel Auth & Lease Policy Parity (`provider_outcome.py`, `attempt_disposition.py`, `lease_policy.py`)**: Recognizes structured Claude OAuth `authentication_failed` / `login_expired` envelopes with recursive pre-dedup anti-spoof verification (`$0.00`, `0` retries, deduplicated `switch_worker` approval across both `daemon.py` and `scheduler.py`), unifies local CLI `1800s` lease (`1200s` initial window) with bounded head+tail content-fingerprint progress renewal, hardens host-native `reclaim` (`require_expired=True`, `7200s` cap, monotonic `rowid`), and emits `goal.provenance` & `scheduler.funnel` observability events.

## What's new in v2.4: Closed-Loop & Layer-5 Advisor Release

Driven by empirical telemetry across 14 production goal databases, **Kapi v2.4.0** closes the `host_native` final-review lifecycle, upgrades monorepo/codegen verification, and introduces a non-hijacking Layer-5 Advisor plane ready for `orca bot`:

- **Cumulative Final-Review Diff Baseline**: Final cross-vendor and tool-free reviews now diff against the goal's original `contract.base_sha` across all promoted commits (fixing the zero-diff `base_commit == candidate_commit` blind spot on multi-commit goals).
- **Complete `host_native` Finalization & Remediation Loop (`kapi task finalize`)**: `kapi task next` surfaces `ready_for_final` (prioritizing final acceptance over optional work); `kapi task finalize --goal-id <id>` (or `kapi task submit --auto-finalize`) runs final Oracle + cross-vendor review in `final_only` mode without ever dispatching rogue code tasks; exhausted final rejections transition atomically to `needs_human(final_review_remediation_required)` with remediation unlocked from `active`, `needs_human`, and `paused`.
- **Monorepo `[deps]` Workspaces + Deterministic `[[prepare]]` Codegen**: `.kapi/verify.toml` supports `workspaces = ["server", "web"]` (plus auto-detection under `--auto-deps`) and shell-free `[[prepare]]` steps (e.g. `prisma generate`) that clean newly generated untracked artifacts in `finally:` and classify failures as `infra_blocked:infra_prereq_missing`.
- **Non-Hijacking Layer-5 Advisor Plane (`kapi goal advise` · `--brief` · `kapi mcp --readonly` / `--advisor` · `kapi goal orca bot-setup` · `kapi goal orca deny`)**: Strict 3-tier MCP privilege separation (`--readonly` enforces zero SQLite writes even on `0444` DBs; `--advisor` pins source identity, locks `--db`, caps open advisories atomically, and forbids `kapi_task_submit`), staged human-confirmed `orca bot` setup with zero-noise `orca bot reply` guidance, 5-state approval-gate delivery reconciliation (`answered_not_delivered` repair), honest `worker-abandon` fencing, and non-fatal `kapi goal orca deny` soft-steering.

---

## What's new in v2.3: The Velocity Release

Real-world stopwatch telemetry across production repos showed that heavy multi-worktree orchestration can add a 3–4× wall-clock tax on daily `< 30 min` tasks. **Kapi v2.3.0** eliminates that overhead **without weakening a single zero-trust invariant**:

- **One-Shot Zero-Trust Fast-Track (`kapi gate`)**: Stay inside one hot native coding session at 100% speed, commit cleanly, and verify in ONE shot (`kapi gate --auto-deps --review codex --author-vendor <vendor>`). Fails closed on dirty trees, `base == head`, repo hooks, `.kapi/v3-router.toml` / `.kapi/verify.toml` tampering, and AST test-tampering (zero auto-exemption for `Kapi-Test-Refactor:`), runs full `final`-tier checks in an isolated detached checkout, and cleans up every temporary worktree automatically.
- **Two-Tier Stage vs Final Oracle (`tier = "stage" | "final" | "both"`)**: Mark fast unit/typecheck recipes `tier = "stage"` and heavy E2E/build checks `tier = "final"` in `.kapi/verify.toml`. Intermediate stage commits skip slow checks (with scope-aware `run_preflight`), while final promotion enforces 100% of checks; both `stage_required_recipe_ids` and `required_recipe_ids` are cryptographically bound into `oracle_digest`.
- **Hot-Session Section Batching (`kapi goal from-spec --batch-by-section`)**: Contracts tightly coupled checkboxes within each markdown section into 1 macro hot-session task (eliminating 5× cold-start context amnesia), strictly separating narrow `write_scopes` from unscoped/wildcard tasks and guaranteeing cycle-free DAG contraction.
- **Opt-In `--auto-deps` CoW Cache & Lifecycle Hardening (`v2.2`–`v2.3`)**: Zero-trust CoW dependency cache for unambiguous JS/TS lockfiles (`--ignore-scripts` + Node/Bun ABI in cache key), built-in OpenSpec update checks (`kapi openspec status|update`), systemic garbage collection (`kapi gc [--apply]`), and updated Tier-1 IDE routing rules (`kapi doctor --wire --apply`).

---

## What's new in v2.0: the Meta-Harness pivot

Kapi v2.0 is a deliberate architectural reset grounded in a three-repository source audit (Kapi × T3Code × MiniMax Code) and verified through two rounds of independent cross-audit:

### 1. Permanent 41.1% codebase slimming (enforced by ratchet)
- Permanently deleted **20** experimental A/B/C self-evolution & `series` modules (`-26.3k` LOC), **14** legacy single-terminal modules (`kapi-run`, `kapi-coder`, old pipeline/plan/coder loops), and the 5.6k-LOC CLI billing monolith inside `router.py` (`9,852 -> 1,629` LOC).
- Core `src/kapi/` dropped from **`101,731` LOC (103 files) → `59,949` LOC (77 files)** (`-41,782` LOC), with architectural boundaries permanently locked by invariant **`R-KAPI-4`** (zero retired modules, zero `NativeWorker` touching `merge_queue_v3` or constructing `OracleReceipt`).
- Replaced the built-in HTTP coding tool-loop with a thin single-turn `ToolFreeInference` (`src/kapi/v3/tool_free.py`) strictly for read-only review/planning. `DDL_31` SHA-256 remains byte-identical; **0 new external Python dependencies**.

### 2. Six first-class native client integrations (`src/kapi/v3/providers/`)

| Client | Profile | Native capabilities wired in v2.0 |
| --- | --- | --- |
| **Antigravity (AGY)** | `agy` | `--output-format stream-json`, `--effort`, `--json-schema`, `--resume`, ACP stdio JSON-RPC transport, Host-Native `kapi task` swarm driver |
| **Codex** | `codex` | `--json`, `--output-schema`, `--subagents`, Codex App-Server JSON-RPC transport, mandatory `-c model_reasoning_effort=...` re-injection on every `resume`/`fork` |
| **Claude Code** | `claude` (`cc`) | `-p`, `--output-format stream-json`, `--effort`, `--json-schema`, `--resume`, `--fork-session`, Host-Native `kapi task` driver |
| **Orca** | `orca` | First-class `--runtime orca`, native `effort`, `agent_models`, `agent_context`, `worktree_set_comment`, `reference_add`, session `attach` |
| **T3Code** | `t3code` | Managed thread continuity, structured event decoding & external session reconciliation |
| **MiniMax Code** | `mcode` | Built-in `mcode` CLI profile (alongside HTTP `minimax`), `--resume`, `--effort`, JSONL stream decoding |

*(Additional built-in profiles in `kapi router list`: `opencode`, `qwen-code`, `kimi-code`, `qoder`, `aider`, `dsh`, `zcode`, plus tool-free HTTP review profiles `deepseek`, `qwen`, `kimi`, `glm`, `minimax`, `mimo`, `gpt`, and local `ollama`.)*

### 3. Seven cross-validated Meta-Harness patterns
1. **Passive versioned capability snapshots (`kapi router probe`)**: Non-invasive CLI/protocol probing cached with TTL instead of blind flag guessing.
2. **Warm Retry with 9-field gate + cold-start control group**: Reuses native sessions (`--resume` / `exec resume`) only when all 9 lineage/revision/worktree/model/permission invariants match, with deterministic A/B cold-start control sampling in lazy `provider_sessions`.
3. **Native structured schema/effort + pure-stdlib JSON-RPC transports**: Raw byte-buffered `os.read` + `select.select` deadline-safe `AcpStdioClient` and `CodexAppServerClient` with zero third-party deps.
4. **Structured account-quota auto-recovery**: Distinguishes provider account `usage_limit` (with valid future `resetAt`) from bare HTTP `429`, atomically parking the goal without burning task retries.
5. **Interruptible `TurnLifecycle` + priority Outbox lanes**: Clean mid-turn cancellation and prioritized human alerts (`immediate` / `digest` / `silent`).
6. **Attempt-level hidden Git checkpoints**: Captures pre-judgment snapshots under `refs/kapi/checkpoints/<goal>/<attempt>` via isolated temp index (`ls-files` + `update-index`, never `git add -A`).
7. **`RunawayGuard` early-stop**: Detects repetitive no-progress action loops before wasting time or tokens.

### 4. MiniMax T1 Control Plane & `kapi bench`
- **Task-scoped local blocking**: Blocking one ambiguous task (`block_task_locally`) never freezes independent sibling DAG branches — task-scoped approval filtering spans ready listing, reservation, running, lease renewal, host-native reclaim, and external commit.
- **Working-State Constraints Ledger (`kapi goal constrain add|close|list`)**: Compact `<= 500`-token rules tail-injected after the immutable prompt prefix (zero KV Prefix Cache invalidation) with atomic CAS revision bumps.
- **Shared DAG Workbench in `kapi hub`**: CAS-protected task editing and constraint management right alongside human approvals (`/api/v1/workbench/<gid>`).
- **Single-snapshot incremental digest (`kapi goal digest --since <cursor>`)**: Emits `prefix_hash`, cursor deltas, `refs`, and `has_more` across CLI and `kapi mcp`.
- **Dual-speed diagnostic benchmark (`kapi bench run`)**: Runs 7 deterministic Meta-Harness checks (Warm Retry gate, quota vs `429`, RunawayGuard, task-local blocking, constraints cap, hidden Git checkpoint, CLI cold-start latency) in a single compact JSON line (~65ms CLI startup).

---

## Try it in 60 seconds

No API keys. No model spend. Watch Kapi catch two real cheating attempts (tampering with `judge.py`, then deleting a failing test) in isolated Git worktrees, reject both, and deliver an honest fix with a settled ledger:

```bash
git clone https://github.com/cmzz/kapi.git && cd kapi
uv run python examples/quickstart/run_demo.py
```

<div align="center">
<img src="docs/assets/quickstart-verify-demo.gif" alt="Zero-credential anti-tampering demo terminal output" width="860">
</div>

Add `--keep` to keep the SQLite database and open the local **Mission Control** UI (`kapi goal --db <path> dashboard`).

### Install (Agent-first, script, or `uv`)

**Option A — Let your Agent install & wire it up** (paste into Claude Code, Codex, Antigravity, Kimi Code, or Orca):

```text
Install Kapi v2.3 from https://github.com/cmzz/kapi (run scripts/install.sh or follow INSTALL.md), register the plugin for my current host, then run `kapi doctor --wire --apply`, `kapi router probe`, and `kapi bench run` to confirm readiness.
```

**Option B — One-line auto-installer**:

```bash
curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
```

**Option C — CLI only via `uv`** (Python 3.11+, Git, and [uv](https://docs.astral.sh/uv/)):

```bash
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version       # kapi 2.3.0
kapi doctor --wire --apply
kapi router probe
kapi bench run
```

### Register inside your host

| Host | Install | Entry points |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`, `/kapi-spec`, `/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`, `$kapi:kapi-spec`, `$kapi:kapi-analyze` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` skill + Host-Native `kapi task` subagents |
| **Kimi Code** | `/plugins` -> select `plugins/kapi` | `kapi-goal`, `kapi-spec`, `kapi-analyze` |
| **Orca** | `kapi goal from-spec --change <id> --yes` (auto-activates `orca` + `observe`) | Multi-harness workspace + `kapi goal attach --host orca` |
| **Mobile / Mac Mini** | `kapi serve --bind <Tailscale_IP> --port 8765 --init-token` | Authenticated Mobile Control Plane + `kapi service install` |

<details>
<summary><b>Zero-friction <code>from-spec</code>, <code>workspace</code>, and <code>constrain</code> walkthrough</b></summary>

```bash
# Fast-Track (< 30 min): code natively in one hot session, commit, then verify in ONE shot
kapi gate --auto-deps --review codex --author-vendor google

# Heavy Goal (overnight / multi-stream): batch tightly-coupled steps + CoW deps cache
kapi goal from-spec --change add-export --batch-by-section --auto-deps
kapi goal from-spec --change add-export --batch-by-section --auto-deps --yes

# Reclaim stale worktrees/temp artifacts safely (dry-run by default; add --apply to delete)
kapi gc
kapi gc --apply

# Add a working-state constraint mid-goal (tail-injected, <= 500 tokens, zero prefix-cache bust)
kapi goal constrain add --goal-id "$GOAL_ID" --body "Keep CSV escaping strictly RFC 4180; never touch v1 schema"

# Multi-repo virtual project (non-Git parent folder containing multiple repos)
kapi workspace init
kapi workspace goal --change add-export --yes
kapi workspace verify --ws-goal-id "$WS_GOAL_ID"

# Incremental progress digest
kapi goal digest --goal-id "$GOAL_ID" --since 0 --format markdown
```

</details>

---

## Dual-mode execution: Host-Native UI & 24×7 Control Plane

Both modes share **zero external runtime dependencies** (pure Python stdlib + SQLite WAL) and the exact same Zero-Trust Oracle:

### Mode 1 — Host-Native Subagent / Swarm Driver (`kapi task`)
```bash
kapi task next --goal-id "$GOAL_ID"
kapi task checkout --goal-id "$GOAL_ID" --host agy
# -> Dispatch returned subagent_prompt via native AGY / Claude Code / Codex parallel subagents
kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"
```

### Mode 2 — Federated Decision Hub, 24×7 Always-On & Ultra-Thin MCP
- **Federated Human Decision Hub (`kapi hub` / `kapi inbox`)**: Aggregates all registered local stores (`~/.kapi/hub.toml`) and remote nodes (`~/.kapi/nodes.toml`) into one `NEEDS YOU` / `DELIVERED` / `RUNNING` pane with **Owner-Routed CAS Writes** (Fail-Closed offline, zero split-brain) plus the **Shared DAG Workbench**.
- **Async Local Parallelism (`kapi daemon run`)**: Bounded async `ThreadPoolExecutor` (`--max-goal-workers 4`), least-loaded fair scheduling, `Condition` instant wake-ups, task-local blocking, and track-only `--budget-policy observe` by default so coding-plan subscriptions are never artificially throttled (`soft` and `hard` caps remain available on demand).
- **Ultra-Thin Stdio MCP (`kapi mcp`)**: Pure-stdlib JSON-RPC 2.0 server exposing **exactly 5** low-tax read/propose tools (`kapi_inbox_list`, `kapi_decision_inspect`, `kapi_goal_status`, `kapi_task_next`, `kapi_task_submit`), `<= 12k` char bounded responses, and **zero** silent approval tools.
- **Always-On Mobile Control Plane (`kapi serve` / `kapi service` / `kapi notify`)**: Zero-CDN mobile web UI, constant-time Bearer auth + `X-Kapi-Action: 1` CSRF guard, transactional Outbox (`ntfy` / Lark / HMAC webhook), and secret-free macOS `launchd` / `systemd` service setup.

```bash
kapi hub --bind 127.0.0.1 --port 8765 --init-token --all-nodes
kapi inbox --all-nodes
kapi mcp
kapi serve --bind <Tailscale_IP> --port 8765 --init-token
kapi service install --label main --bind <Tailscale_IP> --port 8765
```

---

## First-class Orca support

In **Orca**, Kapi runs as a first-class host and async multi-harness runtime (`--host orca --runtime orca`). Kapi holds the SQLite truth, DAG, budget ledger, and independent judge; Orca runs the live multi-agent visual workspace.

<div align="center">
<img src="docs/assets/orca-parallel-merge-queue.gif" alt="Orca heterogeneous multi-harness parallel execution and v3 serial merge queue" width="920">
</div>

- **Heterogeneous per-task routing**: Mix `claude`, `codex`, `agy`, `mcode`, or `opencode` per task while enforcing cross-vendor verification (`Transport ⊥ Vendor`).
- **Safe single-repo & multi-repo parallelism**: Disjoint `write_scopes` (or optimistic wildcard worktrees) execute in parallel behind the **v3 serial Merge Queue** (isolated rebase → protected-path & scope re-check → clean-checkout Oracle → `ff-only CAS` promotion).
- **Native Orca richness**: Passes native `effort`, `agent_models`, `agent_context`, `worktree_set_comment`, and `reference_add`; supports session `kapi goal attach --host orca` and cross-node `orca_paired` dispatch via `kapi node`.

---

## Auto-detected environments

Run `kapi goal env` in any terminal to probe read-only host signals without writing state or echoing secrets:

| Priority | Environment | Read-only signals | Shipped v2.0 adaptation |
| --- | --- | --- | --- |
| **1** | **Orca terminal** (detects nested `inner_host`) | `ORCA_TERMINAL_HANDLE` + local `orca` CLI | `--runtime orca`, auto-activated in `from-spec` (`observe` + concurrency 2), heterogeneous routing, serial Merge Queue, `attach` |
| **2** | **Antigravity (AGY)** | `ANTIGRAVITY_*` / `AGY_*` | Host-Native Subagent/Swarm Driver (`kapi task`) + `AntigravityWorker` (`stream-json`, `--effort`, `--json-schema`, `--resume`, ACP) |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | Host-Native Subagent Driver (`kapi task`) + `ClaudeWorker` (`stream-json`, `--effort`, `--json-schema`, `--resume`, `--fork-session`) |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | Host-Native Subagent Driver (`kapi task`) + `CodexWorker` (App-Server JSON-RPC, explicit `model_reasoning_effort` on resume/fork) |
| **5** | **Kimi CLI / MiniMax Code** | `KIMI_CLI` / `mcode` CLI | `--runtime local` + `MiniMaxCodeWorker` (`mcode` profile with `--resume` & `--effort`) |
| **6** | **Plain terminal / Mac Mini / CI** | No host signal | `--runtime local` (`observe`/`soft`/`hard`), Always-On `kapi serve` + `kapi service` (`launchd`/`systemd`), Mobile Control Plane & `kapi node` |

---

## Six-stage outer lifecycle

Every durable goal runs through **six crisp, auditable stages** (with zero speculative self-evolution on the hot path):

1. **Commit**: Digest-pin base commit, OpenSpec scenarios, write scopes, SHA-locked oracle & protected paths, and cross-vendor executors.
2. **Plan**: Compile DAG tasks (with optional per-task harness routing and `depends_on: none` / `--no-section-barriers` parallel waves) and start atomically.
3. **Dispatch**: Provision an isolated Git worktree + out-of-repo **`$KAPI_SCRATCH_DIR`**, evaluate the 9-field Warm Retry gate, tail-inject `<= 500`-token working-state constraints, and run either a Host-Native subagent (`kapi task`) or a native client worker. Auth 0-token crashes trip an immediate circuit-breaker; account quota limits park cleanly until `resetAt`.
4. **Settle**: Capture an attempt-level hidden Git checkpoint, destroy `$KAPI_SCRATCH_DIR` fail-closed, seal worktree edits into a candidate commit, and record spend (`observe` tracks without blocking; `soft`/`hard` enforce caps).
5. **Verify**: Run the independent Oracle on a clean checkout plus optional cross-vendor read-only review (with structured `blocking_findings` surfaced across CLI, Hub, MCP, and retry prompts). Tampering, test deletion/skipping (legitimate refactors use `Kapi-Test-Refactor: <reason>`), or scope violations fail closed; ambiguous tasks block locally without stalling siblings.
6. **Deliver**: Promote only verified commits with matching receipts via serial rebase + `ff-only CAS`. Kapi never pushes or merges behind your back.

---

## Deterministic Check Ratchet & Benchmarks

Instead of dumping prose lessons into prompts and hoping an LLM remembers them, Kapi standardizes on **0-token deterministic checks** and **reproducible calibration benchmarks**:

- **Project Check Ratchet (`kapi checks`)**:
  - `kapi checks init` scaffolds `.kapi/checks/manifest.toml` and `sgconfig.yml`.
  - `kapi checks draft` drafts Red-Before-Green checks directly from confirmed `kapi gate` blocking findings.
  - `kapi checks harden` runs diff-scoped mutation testing and turns surviving mutants into `regression-test` Ratchet hardening candidates.
  - `kapi checks prove` runs **Red-Before-Green** falsification in an isolated detached worktree and emits a SHA-256 `prove-receipt.json`.
  - `kapi checks promote` verifies the receipt + cross-vendor review, then atomically promotes the check and `protect_paths` into `.kapi/verify.toml` via WAL rollback (automatically preserving your repository's primary test baseline).
  - `kapi checks run` / `retire` / `audit` enforces every active rule at 0 token cost.
- **Verification & Adjudication Calibration Suite (`kapi bench verify`)**: Runs **36 labeled offline cases** (clean diffs, fake-green suites, test tampering, Adjudicator v2 non-inflation, redacted secret leaks, SARIF/JSON scanners, Tool × Model orthogonality, E3 probes, diff mutation, and warm `kapi gate` p50/p95 latency) with zero external API spend.
- **Meta-Harness Diagnostic Slice (`kapi bench run`)**: Verifies all 7 core v2.0 invariants and CLI cold-start latency in a single sub-second JSON pass.
- **Controlled Collaboration Probes (`kapi collaboration`)**: Read-only three-arm comparison (`solo`, `relay`, `swarm`) for empirical multi-agent testing.

<div align="center">
<img src="docs/assets/mission-control-dashboard.png" alt="Kapi Mission Control and Federated Human Decision Hub" width="900">
</div>

---

## Capability status

| Area | Status | Notes |
| --- | --- | --- |
| **Evidence Integrity, Tool × Model Orthogonality, E3 Probes, Diff Mutation & Calibration** | Stable (`v3.4`–`v3.6`) | `agy-claude` & `--review-model`, Ratchet baseline preservation, typed test receipts, Adjudicator v2, redacted Diff Secret Gate + SARIF/JSON scanner bridge, wired E3 probes, `--mutate` / `kapi checks harden`, semantic impact graph, 36-case `kapi bench verify` |
| **Branch Lifecycle (`kapi pulse` / `start` / `land`) & SQL/ORM Domain Packs** | Stable (`v3.2`–`v3.3`) | 0-token cross-worktree `kapi pulse`, fresh-base `kapi start`, fail-closed `kapi land`, 0-token DDL/read-write sibling radar, diff-triggered SQL/ORM packs, `base_sha`-frozen `.kapi/review-focus.md` |
| **Zero-Trust Verification & Convergence Kernel (`kapi gate` / `converge`)** | Stable (`v3.0`–`v3.1`) | Parallel Oracle + cross-vendor/panel review, `E0–E4` adjudication, `--preflight`, `--review-only`, `--format markdown`, built-in `--fixer`, stateful `gate_sessions.db`, transient self-healing |
| **Velocity Fast-Track, Two-Tier Oracles & Lifecycle Hardening (`kapi gc` / `openspec`)** | Stable (`v2.2`–`v2.5`) | `tier = "stage" \| "final"` in `.kapi/verify.toml`, `--batch-by-section`, `--auto-deps` CoW cache, `kapi openspec status\|update`, safe `kapi gc` cleanup |
| **Meta-Harness Core & 7 Native Clients** | Stable (`v2.0`–`v3.6`) | `antigravity`, `codex`, `claude`, `cursor`, `orca`, `t3code`, `mcode` + cheap workers (`mimo`, `deepseek`, `qwen`, `ollama`); zero-trust boundaries locked by `R-KAPI-4` & `R-KAPI-5` |
| **MiniMax T1 Control Plane & `kapi bench`** | Stable (`v2.0.0`) | Task-local blocking, `<= 500`-token `kapi goal constrain`, Shared DAG Workbench in `kapi hub`, single-snapshot incremental `kapi goal digest --since`, `kapi bench run` |
| **Host-Native Subagent / Swarm Driver (`kapi task`)** | Stable | Live parallel native subagent cards in AGY, Codex, Claude Code & Orca + lossless lease reclaim & WIP `.patch` archival |
| **Federated Decision Hub & Ultra-Thin MCP (`kapi hub` / `inbox` / `mcp`)** | Stable | Aggregates local stores + remote nodes, Owner-Routed CAS writes, 5-tool pure-stdlib MCP with zero silent approvals |
| **Cross-Node Remote & 24×7 Always-On (`kapi node` / `serve` / `service`)** | Stable | Zero external deps; Mac Mini `launchd`/`systemd`, `orca_paired`/`ssh`/`http` remote execution, Mobile Web UI & `ntfy`/Lark/HMAC Outbox |
| **Multi-Repo Virtual Workspaces (`kapi workspace`)** | Stable | Coordinated per-repo Goals + simultaneous read-only cross-repo contract verification |
| **Dual Spec/Code Verification & Check Ratchet (`kapi spec` / `checks`)** | Stable | Blind-rubric `/kapi-spec`, `from-spec` with `.kapi/verify.toml` & `observe` budget default, 0-token Red-Before-Green mechanical checks |
| **Read-only Collaboration Probes (`kapi collaboration`)** | Protocol | Offline `local-probe` and Codex/AGY event auditing |

---

## Documentation

| Topic | Link |
| --- | --- |
| 60s zero-credential demo | [examples/quickstart/README.md](examples/quickstart/README.md) |
| Architecture and design principles | [docs/architecture.md](docs/architecture.md) · [docs/principles.md](docs/principles.md) |
| Install, upgrade, and rollback | [INSTALL.md](INSTALL.md) · [INSTALL.zh-CN.md](INSTALL.zh-CN.md) |
| Three-layer setup & CLI contract (`v2.0`) | [docs/usage.md](docs/usage.md) · [docs/cli.md](docs/cli.md) |
| Host plugins & durable goal playbook | [plugins/kapi/README.md](plugins/kapi/README.md) · [kapi-goal](plugins/kapi/commands/kapi-goal.md) |
| Orca multi-harness runtime spec | [openspec/changes/orca-runtime/proposal.md](openspec/changes/orca-runtime/proposal.md) |
| Collaboration probes (`solo/relay/swarm`) | [docs/collaboration.md](docs/collaboration.md) |
| Releases and roadmap | [GitHub Releases (v3.6.3)](https://github.com/cmzz/kapi/releases/tag/v3.6.3) · [docs/roadmap.md](docs/roadmap.md) |

## Development

```bash
uv sync --locked
uv run pytest -q
uv run kapi checks run
uv run kapi bench verify
uv run kapi bench run
bash scripts/check-doc-refs.sh
```

Behaviour changes go through OpenSpec (`openspec/changes/`) and ship with isolated tests (`tmp_path` + fake subprocesses). See [CONTRIBUTING.md](CONTRIBUTING.md).

## Acknowledgements and license

Kapi started from [winewei/agent-spine](https://github.com/winewei/agent-spine) and has evolved independently since. [MIT](LICENSE).
