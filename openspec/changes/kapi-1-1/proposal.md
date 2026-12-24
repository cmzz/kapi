# Proposal: Kapi v1.1 — Zero-Friction Launch, Multi-Repo Workspace & Deep Empirical Verification

## Why

Real-world overnight multi-repo dogfooding (`PikPak Referral`: non-Git aggregator directory containing independent Go backend and Vue frontend Git repos) exposed why `kapi-spec` achieved high adoption while `kapi-goal` was bypassed:

1. Starting a contract-bound `kapi-goal` currently requires hand-writing a Kapi v2 Oracle script (`KAPI_ORACLE_INPUT` / `describe` / `KAPI_ORACLE_OUT`) and executing a 7-step CLI ceremony, with no bridge from frozen OpenSpec `tasks.md` into Goal tasks.
2. Non-Git multi-repo workspaces fail with `env_missing` in `kapi status` and lack a multi-repo coordination and cross-repo contract verification layer; single-repo `kapi-spec` reviews missed 6 cross-repo contract P0/P1 breaks.
3. `kapi-spec` counts all `critical`/`high` findings equally without filtering unanchored or stylistic `noise`, wasting `max_rounds=3`.
4. Current v3 Evidence Review truncates diffs to 4,500 bytes and runs tool-free in an empty directory, missing cross-file and cross-repo defects that read-only full-repo reviews and real-dependency checks catch.

## What Changes

- **Slice 1 (`kapi-spec` Anchor+Noise Filter & Cross-Repo Read-Only Review)**:
  - Add deterministic anchor/noise classification in `parse_spec_review()` (`src/kapi/spec_pipeline.py`) and extend `SPEC_REVIEW_SCHEMA` (`src/kapi/schema.py`) with `defect_type`, `anchor`, and `cross-repo-contract` category. Unanchored/stylistic `high` findings route to `noise` (do not block or consume fix rounds), while unanchored `critical` findings are surfaced for escalation rather than silently discarded.
  - Add repeatable `--extra-repo` (and automatic parent `.kapi/workspace.toml` lookup) read-only mounting in `kapi spec review/interrogate/write`, with pre/post `git status` & `HEAD` immutability checks on every extra repo.
  - Emit a ready-to-run `kapi goal from-spec` command on `kapi-spec` clean completion.
- **Slice 2 (`kapi goal from-spec`, `.kapi/verify.toml` Recipes, `command_gate` Oracle Adapter & Read-Only Sandboxed Review)**:
  - Add `src/kapi/v3/verify_recipes.py` for declarative `.kapi/verify.toml` checks (`argv` array default `shell=False`, auto-protected SHA-256 paths, `requires_bin` preflight, Fail-Closed `infra_blocked` on missing required infra).
  - Add `src/kapi/v3/oracle_adapter.py` supporting honest `coverage_mode = "command_gate"` (real detached checkout + protected paths + AST tampering check + structured receipt, never fabricating fake per-scenario v2 checks).
  - Add `src/kapi/v3/readonly_review.py` providing genuine read-only sandboxed cross-vendor review over clean detached candidate commit checkouts (replacing 4.5KB truncated tool-free review as the default effectiveness-first gate).
  - Add `src/kapi/v3/from_spec.py` + `kapi goal from-spec` single-command launcher importing `tasks.md` DAG, running preflight, and defaulting to soft observability budget (`total=200`, `daily=100`).
- **Slice 3 (Phase 3 Multi-Repo Workspace Coordinator — Arch A)**:
  - Add `src/kapi/v3/workspace.py` + `.kapi/workspace.toml` coordinator over independent per-repo v3 Goals.
  - Support non-Git aggregator directories in `kapi status` and `kapi workspace {init,status,goal from-spec,verify,digest}`.
  - Run Cross-Repo Read-Only Sandboxed Verification + `[cross_repo]` recipes over an immutable `{repo_key -> candidate_sha}` detached checkout set before recording Composite Checkpoints.

## Non-Goals

- Rewriting v3 single-repo SQLite tables (`goals`/`checkpoints`) into a monolithic multi-repo schema (Arch B rejected).
- Hardcoding framework-specific Go/Vue/Docker commands inside Kapi core.
- Fine-grained per-token billing micro-optimization (cost ledger is observability + runaway circuit-breaker only).

## Impact

- New modules: `src/kapi/v3/verify_recipes.py`, `src/kapi/v3/oracle_adapter.py`, `src/kapi/v3/readonly_review.py`, `src/kapi/v3/from_spec.py`, `src/kapi/v3/workspace.py`.
- Minimal bounded edits to `src/kapi/schema.py`, `src/kapi/spec_pipeline.py`, `src/kapi/engines.py`, `src/kapi/status.py`, `src/kapi/cli.py`, `src/kapi/v3/{contracts,oracle,cli_v3,store,daemon}.py`.
- Anti-bloat caps: `store.py` ≤ +100 net lines, `daemon.py` ≤ +120 net lines, `router.py` ≤ +50 net lines.
