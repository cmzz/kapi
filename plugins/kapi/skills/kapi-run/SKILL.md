---
name: kapi-run
description: Run the canonical kapi implementation, review, fix, and archive workflow natively in Claude Code, Codex, or Kimi Code. Use for long-running coding goals or existing OpenSpec changes.
---

# Kapi Run — Host adapter

This skill is a host adapter, not a second workflow definition.

1. Read `../../commands/kapi-run.md` completely before taking workflow actions.
2. Follow every phase, branch, gate, retry rule, RESULT schema, and stop condition in that file.
3. Apply only the host mappings below. If this file and the canonical workflow differ, the canonical workflow wins.
4. This file may contain host-adapter mapping tables for more than one host (each headed `### <Host> host adapter mapping`). Identify your own host identity from your own runtime context (you already know whether you are Claude Code, Codex, or Kimi Code — this file does not tell you). Apply only the mapping table headed with your host's name. MUST NOT read, follow, or otherwise apply any mapping table headed with a different host's name, even when both tables are present in the same file.

## Host mappings

### Codex host adapter mapping

- Run the canonical `kapi init` command with `--runtime-host codex`, preserving its existing `--auto` and other arguments.
- Map Claude `TodoWrite` usage to Codex plan updates.
- Map a Claude `Agent` spawn to an isolated Codex sub-agent. Pass the canonical `.spawn_prompt` unchanged and require the sub-agent to read `.prompt_file` before acting. The sub-agent is the coder; the main session remains the orchestrator.
- Map `AskUserQuestion` to Codex's user-input mechanism. In `--auto` mode, keep the canonical prohibition on asking the user.
- `kapi review run` has built-in backend-aware routing: with no explicit `[review].engine` configured, artifacts generated with `backend=codex` default to Claude review, and all other generators (claude/kimi/mimo) default to Codex review. An explicit `--engine` or configured `[review].engine` is always honored (subject only to the generation⊥verification orthogonality and MiMo-exec-only invariants). Never silently fall back to a different engine if the selected one is missing or fails; report the existing structured dependency/review failure.

### Kimi host adapter mapping

- Run the canonical `kapi init` command with `--runtime-host kimi`, preserving its existing `--auto` and other arguments.
- Map Claude `TodoWrite` usage to Kimi's own todo tool.
- Call the `Agent` tool without explicitly passing `subagent_type` (or explicitly pass `subagent_type="coder"`, Kimi's built-in default profile) — a custom profile named for this kapi coder is not assumed to exist. Pass the canonical `.spawn_prompt` unchanged and require the sub-agent to read `.prompt_file` before acting. The sub-agent is the coder; the main session remains the orchestrator.
- Map `AskUserQuestion` to Kimi's user-input mechanism. In `--auto` mode, keep the canonical prohibition on asking the user.
- `kapi review run` has built-in backend-aware routing: with no explicit `[review].engine` configured, artifacts generated with `backend=kimi` default to Codex review (only codex-generated artifacts default to Claude review). An explicit engine choice (e.g. `--engine claude`) is always honored. Never fall back to Kimi self-review if the selected engine is missing or fails; report the existing structured dependency/review failure.

Keep all `kapi` state, record, telemetry, gate, archive, and finalization calls exactly as defined by the canonical workflow.

Do not rewrite phase logic, directly edit kapi state, or perform reviewer work in the coding sub-agent.
