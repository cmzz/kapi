# Proposal: Kapi 3.1 — Outer-Loop Control Plane Hardening & Professional CLI Delegation Boundary

## Why

Review of the original durable goal harness identified two problems.

1. **Inner-Loop Scope Creep (Rebuilding a Weak Coding Agent Runtime)**:
   - Adding HTTP tool-loop Micro-Compaction + out-of-worktree Spill files, automatic `MEMORY.md` Sleep-Time export/re-injection, default `ToolRegistry` path prompt injection, and KV-Cache dual-template prompt splitting duplicated inner-loop capabilities that professional coding CLIs (`codex`, `claude`, `opencode`, `qwen-code`, `dsh`) already maintain—while acting as 100% dead code on `adapter="cli"` paths, double-injecting falsified routes, and referencing hard-coded native tool names (`list_files`, `edit_file`) that conflict with external CLIs.
2. **Outer-Loop Safety & CLI Delegation Gaps**:
   - **P0 Missing Receipt Promotion**: `oracle.py` still allowed `rc == 0` promotion when `$KAPI_ORACLE_OUT` was never written.
   - **P0 Stale Review Lease Overwrite**: Late-returning expired evidence-review leases could settle and overwrite verification decisions or promote candidates after another lease reclaimed the attempt.
   - **P1 Ungrounded Review Approval & Transient Fault Misclassification**: The cross-vendor evidence reviewer accepted empty `{"verdict": "approve"}` or hallucinated excerpts not present in the candidate diff/receipt, and treated transient reviewer API/network failures as candidate code rejections (`falsified_route`), wasting worker budget and poisoning failure memory.
   - **CLI Delegation Blockers**: External CLIs running under sandboxes (e.g., Codex `workspace-write` where `.git` may be read-only) failed when required to run `git commit` themselves; `budget_policy` lacked an explicit `hard` vs. `soft` tiering to run metered CLIs (`codex`, `opencode`, `dsh`) honestly without faking zero rates; CLI JSONL billing ignored `cached_input_tokens` discounts; and Codex lacked a 3.x `skills/kapi-goal/SKILL.md` host adapter.

## What Changes

Establish the **Kapi 3.1 Architecture Boundary** ("Outer-Loop Control Plane owned by Kapi; Inner-Loop Execution delegated to Host / Professional CLIs"):

1. **Strip Inner-Loop Redundancy & Freeze Legacy HTTP Coding Loop**:
   - Remove `_micro_compact_messages` / `_make_safe_spill_dir` from `src/kapi/v3/router.py`.
   - Remove automatic Sleep-Time `MEMORY.md` export/injection, default `ToolRegistry` prompt injection, and KV-Cache dual-template prompt splitting (`_build_worker_system_prompt` / `include_static_context`) from `src/kapi/v3/daemon.py`, unifying on a clean host-agnostic worker prompt with concise Ralph Loop retry handoff.
   - Freeze the existing 3.0 5-tool `openai_compat` coding loop as a baseline (no expansion), while preserving `enable_tools=False` tool-free HTTP inference for independent evidence review and replanning.
   - Keep `BoundedMemoryStore` and `ToolRegistry` (including atomic `fsync` writes) in `src/kapi/v3/registry.py` as explicit standalone CLI/library primitives.
2. **Harden Outer-Loop Verification & Lease Ownership (P0/P1)**:
   - Enforce authoritative `$KAPI_ORACLE_OUT` JSON receipt presence (`require_receipt=True` in `run_oracle`; strict boolean `passed`).
   - Enforce `verify_attempt=(attempt_id, verify_token)` ownership inside `settle_auxiliary_budget` together with `claim_verifying_review_lease` / `release_verification_lease` (decoupling idempotent late cost settlement from verdict authority).
   - Require grounded evidence for `approve` verdicts (non-empty reason + ≥1 strictly `upheld` claim whose `source_excerpt` has ≥6 non-whitespace chars and ≥2 alphanumeric chars and appears verbatim inside the exact bounded diff/receipt payload sent to the reviewer; zero `refuted` claims).
   - Classify reviewer transport/timeout/parse exceptions as `defer` (`action="verification_deferred"`) after durably persisting the Oracle receipt (Fault Point 3), releasing the verification lease for prompt retry without polluting `falsified_route`, and escalating to `needs_human` (`blocked_code="verifier_review_unavailable"`) after 3 consecutive infra failures while preserving the paid candidate across polls and approval resume.
3. **Enable Honest External CLI Delegation & Multi-Host 3.x Entry**:
   - Add explicit `budget_policy` (`hard` | `soft`, default `hard`) on goals, retain full reservations (`actual_usd=None`) for paid non-JSON CLIs whose multi-turn token usage is unmeasured, and require multi-provider aggregator CLIs (`opencode`, `aider`) to pin an underlying model vendor before cross-vendor pairing.
   - Move candidate Git commit sealing authority to Kapi (`_seal_uncommitted_worktree_candidate`): verify `wt/.git` points strictly to `<repo_root>/.git/worktrees/<name>` on `attempt_branch`, pre-check `protected_paths` hashes and `.gitattributes` driver rules, and commit hermetically with `core.hooksPath=/dev/null`, `core.fsmonitor=false`, and `commit.gpgsign=false`.
   - Upgrade CLI JSONL billing (`codex exec --json`, `claude -p --output-format json`) with `cached_input_tokens` discount support (`cached_input_usd_per_1m`) and safe proxy / CLI home environment passthrough.
   - Ship multi-host `plugins/kapi/skills/kapi-goal/SKILL.md` (with isolated Codex and Kimi host adapter mappings) and align `commands/kapi-goal.md` defaults with actual runtime behavior.

## Capabilities

- **New Capabilities**:
  - `v3-outer-loop`: Hardened outer-loop verification, lease-fenced cross-vendor evidence review, tiered `hard` / `soft` budget policy, and Kapi-controlled candidate sealing for external coding CLIs.

## Non-Goals

- Do NOT delete the frozen 3.0 5-tool HTTP coding loop before running real head-to-head cost/pass-rate benchmarks against external CLIs.
- Do NOT expand inner-loop runtime primitives (no context compaction, spill files, prompt-cache template splitting, or LSP/patch tool loops inside `kapi`).
- Do NOT claim OS-level multi-user physical read isolation for `holdout_dir` when worker and daemon share the same OS user; enforcement relies on out-of-repo path separation and pre/post SHA-256 integrity checks.
- Do NOT build an OS service supervisor (`launchd`/`systemd`) inside `kapi`; `kapi daemon` focuses on deterministic crash reconciliation upon restart.
