---
name: kapi-goal
description: Start, inspect or resume a durable OpenSpec goal with Kapi. Use when cross-session work, explicit spending limits or independent acceptance is required.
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

### Orca host adapter mapping

- Inside an active Orca terminal (`ORCA_TERMINAL_HANDLE` set and `orca` on PATH), Kapi automatically detects `--host orca` and activates `--runtime orca` (`budget_policy = soft`, `max_concurrency = 2`, strong cross-vendor generator/verifier defaults) for maximum effectiveness and throughput. Run `kapi goal env` to inspect detected capabilities, or pass `--runtime local` to explicitly force local execution.
- Prefer single-command `kapi goal from-spec --change "$CHANGE"` (add `--yes` to launch) for OpenSpec changes backed by `.kapi/verify.toml`, `.kapi/config.toml` `[verify]`, or standard test suites (never ask the user to hand-write a v2 Oracle script or micro-negotiate soft budget caps), and `kapi workspace {init,status,goal,verify,digest}` when operating from a non-Git virtual multi-repo project directory.
- Bind or recover a disconnected Orca coordinator session with `kapi goal attach --host orca --goal-id "$GOAL_ID"`.
- Mirror pending Kapi approvals to Orca Decision Gates (`kapi goal orca sync-gates`), and commit human decisions through `kapi goal approve --host orca --revision "$REVISION"` before resolving the mirrored Orca gate.

Keep all `kapi` state, record, telemetry, gate, archive, and finalization calls exactly as defined by the canonical workflow.
