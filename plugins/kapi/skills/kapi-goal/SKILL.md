---
name: kapi-goal
description: Start, inspect, or resume a durable Kapi OpenSpec goal with clean-checkout Oracle acceptance, cross-vendor verification, and serial Merge Queue. Use when implementing a frozen OpenSpec change, running overnight/unattended multi-task work, coordinating cross-repo workspaces, checking `kapi inbox` decisions, or resuming a `.kapi/` goal (OpenSpec 实施 / 过夜无人值守 / 多任务并行 / 独立防作弊验收 / 跨仓 workspace / 查待批或续跑 goal). Do NOT use for quick single-file bugfixes, simple Q&A, or ad-hoc single-turn edits.
---

# Kapi Goal

1. Read `../../commands/kapi-goal.md` completely before taking workflow actions.
2. Follow every phase, branch, gate, retry rule, RESULT schema, and stop condition in that file.
3. Apply only the host mappings below. If this file and the canonical workflow differ, the canonical workflow wins.
4. Select the heading matching the current host. You MUST NOT read, follow, or otherwise apply any mapping table headed with a different host's name.

### Codex host adapter mapping

- Use `--host codex`. Present the preview in the current task and ask for missing authorization through Codex user input.

### Claude Code host adapter mapping

- Use `--host claude`. Present the preview and use AskUserQuestion for missing authorization.

### AGY host adapter mapping

- Use `--host agy`. Present the preview in Antigravity. Collect missing authorization in interactive mode or report the blocking decision in headless mode.

### Kimi host adapter mapping

- Use `--host kimi`. Present the preview and collect missing authorization using Kimi's interaction mechanism.

### Cursor host adapter mapping

- Use `--host cursor`. Present the preview in Cursor chat and confirm authorization before running `--yes`. Use read-only `kapi mcp` tools (`kapi_goal_status`, `kapi_inbox_list`) to track progress and never auto-approve human decisions.

### T3Code host adapter mapping

- Use `--host t3`. Present the preview in the T3Code thread and confirm authorization before launching. Keep `T3CODE_HOME` intact and rely on `kapi task checkout`/`submit` or `kapi daemon run` for isolated worktrees and Merge Queue promotion.

### Orca host adapter mapping

- Inside an active Orca terminal (`ORCA_TERMINAL_HANDLE` set and `orca` on PATH), Kapi automatically detects `--host orca` and activates `--runtime orca`; outside an Orca terminal, `--runtime auto` resolves to `local` (reported transparently via `runtime_resolution` and `goal.provenance`). Note entry-point defaults: `kapi goal from-spec` defaults to `budget_policy = observe`, `max_concurrency = 4`, `--verifier-review final` (with remediation-aware convergence, or `--verifier-review progressive` for risk-based mid-goal checkpoints); low-level `kapi goal create` defaults to `soft` + `max_concurrency = 2` on `orca` and `hard` on `local`. Run `kapi goal env` to inspect detected capabilities, or pass `--runtime local` to explicitly force local execution.
- Prefer fast-track `kapi gate --auto-deps [--review codex --author-vendor <vendor>]` for single-session features (`< 30 min`) without multi-worktree cold-start overhead.
- Prefer single-command `kapi goal from-spec --change "$CHANGE" --batch-by-section --auto-deps` (add `--yes` to launch) for multi-stream/overnight OpenSpec changes backed by `.kapi/verify.toml` (supports two-tier `tier = "stage" | "final"`, monorepo `workspaces`, and deterministic `[[prepare]]` codegen), `.kapi/config.toml` `[verify]`, or standard test suites, and `kapi workspace {init,status,goal,verify,digest}` when operating from a non-Git virtual multi-repo project directory.
- After all required host-native code tasks pass, run `kapi task finalize --goal-id "$GOAL_ID"` (or `kapi task submit --auto-finalize`) to run cumulative final Oracle + cross-vendor review; check `kapi goal status --goal-id "$GOAL_ID" --brief` for `next_action` and open Layer-5 advisories (`kapi goal advise list|ack`), attach an Orca Bot advisor via staged `kapi goal orca bot-setup` (`kapi mcp --advisor` vs strict zero-write `kapi mcp --readonly`), and use `kapi goal orca deny` for non-fatal worker permission steering.
- Bind or recover a disconnected Orca coordinator session with `kapi goal attach --host orca --goal-id "$GOAL_ID"`.
- Mirror pending Kapi approvals to Orca Decision Gates (`kapi goal orca sync-gates`), and commit human decisions through `kapi goal approve --host orca --revision "$REVISION"` before resolving the mirrored Orca gate.

Keep all `kapi` state, record, telemetry, gate, archive, and finalization calls exactly as defined by the canonical workflow.
