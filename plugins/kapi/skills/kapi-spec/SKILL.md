---
name: kapi-spec
description: Create, interrogate, and independently review an OpenSpec change (proposal/design/tasks/specs) through the canonical `kapi spec` dual-loop workflow across Claude Code, Codex, Antigravity (AGY), Cursor, T3Code, or Kimi Code. Use when drafting or reviewing a formal OpenSpec change before durable implementation (写 OpenSpec 规格 / 立项盘问 / 独立跨厂商 Spec 评审). Do NOT use for quick single-file bugfixes, simple Q&A, or ad-hoc edits.
---

# Kapi Spec — Host adapter

This skill is a host adapter, not a second workflow definition.

1. Read `../../commands/kapi-spec.md` completely before taking workflow actions.
2. Follow every phase, branch, gate, retry rule, RESULT schema, and stop condition in that file.
3. Apply only the host mappings below. If this file and the canonical workflow differ, the canonical workflow wins.
4. This file may contain host-adapter mapping tables for more than one host (each headed `### <Host> host adapter mapping`). Identify your own host identity from your own runtime context (you already know whether you are Claude Code, Codex, or Kimi Code — this file does not tell you). Apply only the mapping table headed with your host's name. MUST NOT read, follow, or otherwise apply any mapping table headed with a different host's name, even when both tables are present in the same file.

## Host mappings

### Codex host adapter mapping

- Run the canonical `kapi init` command with `--runtime-host codex`.
- Map each `kapi-spec-writer` Claude `Agent` spawn to an isolated Codex sub-agent. Pass `.spawn_prompt` unchanged and require it to read `.prompt_file` before writing artifacts.
- Map `AskUserQuestion` to Codex's user-input mechanism, retaining the canonical `--auto` prohibition.
- `kapi spec review run` has built-in backend-aware routing: with no explicit `[spec_review].engine` configured, specs written by a Codex sub-agent default to Claude review, so no explicit `--engine` is needed. An explicit engine choice is always honored (subject only to the generation⊥verification orthogonality and MiMo-exec-only invariants). A dependency or execution failure stops the review; Codex MUST NOT review its own spec as a fallback.

### Kimi host adapter mapping

- Run the canonical `kapi init` command with `--runtime-host kimi`.
- Map each `kapi-spec-writer` Claude `Agent` spawn to Kimi's `Agent` tool, called without explicitly passing `subagent_type` (or explicitly passing `subagent_type="coder"`, Kimi's built-in default profile) — a custom profile named for this Kapi writer is not assumed to exist. Pass `.spawn_prompt` unchanged and require it to read `.prompt_file` before writing artifacts.
- Map `AskUserQuestion` to Kimi's user-input mechanism, retaining the canonical `--auto` prohibition.
- `kapi spec review run` has built-in backend-aware routing: with no explicit `[spec_review].engine` configured, specs written by a Kimi sub-agent default to Codex review (only codex-written specs default to Claude review). An explicit engine choice (e.g. `--engine claude`) is always honored. A dependency or execution failure stops the review; Kimi MUST NOT review its own spec as a fallback.

### AGY host adapter mapping

- Run `kapi init --runtime-host agy` and delegate spec drafting to an isolated `self` subagent passing `.spawn_prompt` and `.prompt_file`. Cross-vendor review defaults to Codex (`--engine codex`) and never self-reviews.

### Cursor host adapter mapping

- Run `kapi init --runtime-host cursor` and draft artifacts in the isolated worktree. Cross-vendor review runs via `kapi spec review run` using an orthogonal engine (Codex or Claude), never self-reviewing.

### T3Code host adapter mapping

- Run `kapi init --runtime-host t3` in the T3Code thread workspace and draft artifacts following `.prompt_file`. Cross-vendor review runs via `kapi spec review run` using an orthogonal engine.

Keep all `kapi` state, record, telemetry, gate, archive, and finalization calls exactly as defined by the canonical workflow.

The main session orchestrates only. It must not write the specification artifacts itself.
