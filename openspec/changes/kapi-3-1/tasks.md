# Tasks: Kapi 3.1

## 1. OpenSpec & Architecture Boundary
- [x] 1.1 Check ownership and freeze the handover boundary
- [x] 1.2 Author `openspec/changes/kapi-3-1/{proposal.md, design.md, tasks.md, specs/v3-outer-loop/spec.md}`

## 2. Strip Inner-Loop Harness Redundancy
```bash
rg -n "_micro_compact_messages|_make_safe_spill_dir|_maybe_run_sleep_consolidation|_build_worker_system_prompt|_load_qualified_tools_summary" src/kapi/v3 tests
```

- [x] 2.1 Remove `_micro_compact_messages` and `_make_safe_spill_dir` from `src/kapi/v3/router.py`, keeping `enable_tools=False` early return and loopback upstream normalization
- [x] 2.2 Remove Sleep-Time `MEMORY.md` consolidation/loading, default `ToolRegistry` prompt injection, and `_build_worker_system_prompt` KV-Cache dual-template split from `src/kapi/v3/daemon.py`
- [x] 2.3 Restore unified, host-agnostic `_build_worker_prompt` with concise single Ralph Loop retry handoff

## 3. Outer-Loop P0/P1 Hardening & External CLI Delegation
```bash
rg -n "_profile_supports_hard_budget_cap|settle_auxiliary_budget|_run_independent_evidence_review|run_oracle|_extract_cli_billing" src/kapi/v3 tests
```

- [x] 3.1 Enforce `require_receipt=True` in `src/kapi/v3/oracle.py` so missing `$KAPI_ORACLE_OUT` never promotes on `rc == 0`
- [x] 3.2 Add `budget_policy` (`hard` | `soft`, default `hard`) and lease-fenced `settle_auxiliary_budget` + `claim_verifying_review_lease` / `release_verification_lease` in `src/kapi/v3/store.py` and `src/kapi/v3/cli_v3.py`
- [x] 3.3 Enforce grounded `source_excerpt` verification on `approve` claims and `defer` semantics (without `falsified_route` pollution) on reviewer transport/parse faults in `src/kapi/v3/daemon.py`
- [x] 3.4 Implement Kapi-controlled candidate Git commit sealing (`_seal_uncommitted_worktree_candidate`) for sandboxed CLI worktree edits
- [x] 3.5 Upgrade `src/kapi/v3/router.py` CLI billing for `cached_input_tokens`, update `codex` built-in args to include `--json`, and preserve proxy / CLI auth env vars safely
- [x] 3.6 Add Codex host adapter skill `plugins/kapi/skills/kapi-goal/SKILL.md` and update `plugins/kapi/commands/kapi-goal.md`

## 4. Verification & Dual Review Closure
```bash
rg -n "test_kapi_31|missing_oracle_receipt|verifier_review_lease_lost" tests
```

- [x] 4.1 Update & add unit/concurrency/fault-injection tests across `tests/test_v3_oracle.py`, `tests/test_v3_router.py`, and `tests/test_v3_daemon_and_cli.py`
- [x] 4.2 Run full repository `uv run pytest -q` (existing 2.x tests + all v3 tests 100% green)
- [x] 4.3 Review failure handling and independent acceptance.
