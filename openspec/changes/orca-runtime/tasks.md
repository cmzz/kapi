## 1. Phase 0 · Unified External Backend & Store Schema

- [x] 1.1 Create `src/kapi/v3/external_backend.py` defining external backend protocol, normalized lifecycle outcomes, and registry unifying `t3`, `handoff`, and `orca`.
- [x] 1.2 Extend `src/kapi/v3/store.py` with idempotent migrations for `external_dispatches`, `orca_bindings`, `orca_gates`, `goals.execution_runtime`, `goals.max_concurrency`, and `tasks.generator_profile`; replace hardcoded `("handoff", "t3")` revocation checks with `external_backend.is_external_kind`.
- [x] 1.3 Implement `src/kapi/v3/orca_client.py` with versioned CLI executable resolution, `--environment local` pinning, temp-file `--spec-file`/`--body-file`, `ensure_workspace`, `--retry-request`, `request-show`, and all `orca orchestration` verbs.

## 2. Phase 1 · Single-Writer Async Orca Runtime & Host Attach

- [x] 2.1 Update `src/kapi/v3/host.py` to add `"orca"` to `HOSTS` and enforce Transport ⊥ Vendor cross-vendor & soft-budget validation for per-task and Orca profiles, plus read-only environment detection and effectiveness-first Orca auto-activation.
- [x] 2.2 Implement `src/kapi/v3/orca_worker.py` with persist-before-mutate intent, 4-fault-point crash recovery (`request-show` + `worker-list` adoption), `worker-show`/`worker-read` polling, `_seal_external` integration, `worker-stop`/`worker-abandon` `fenced_unknown` quarantine, and `attach_goal` (`run-use` takeover).
- [x] 2.3 Wire minimal non-blocking Orca tick & external reconciliation hooks into `src/kapi/v3/daemon.py` (keeping net delta ≤ 150 lines) and expose CLI subcommands in `src/kapi/v3/cli_v3.py` (`--runtime`, `--max-concurrency`, `add-task --generator`, `goal env`, `goal attach`, `goal orca`).
- [x] 2.4 Update `plugins/kapi/skills/kapi-goal/SKILL.md` with the Orca host adapter mapping.

## 3. Phase 2 · Heterogeneous Per-Task Routing, Parallel Merge Queue, Messaging & Gates

- [x] 3.1 Implement `src/kapi/v3/merge_queue_v3.py` with canonical path `scopes_disjoint`, bounded parallel ready-task selection, and serial isolated rebase → scope/protected recheck → independent Oracle → ff-only CAS promote / eviction.
- [x] 3.2 Update `src/kapi/v3/store.py::reserve_attempt` to allow concurrent code attempts when `max_concurrency > 1` and `write_scopes` are strictly pairwise disjoint, while preserving exact single-writer lock when `max_concurrency == 1`.
- [x] 3.3 Implement structured Orca messaging (`send`/`check`/`reply`) and Kapi `human_approvals` ↔ Orca `gate-create`/`gate-resolve` synchronization in `src/kapi/v3/orca_worker.py`.

## 4. Verification & Dual Review

- [x] 4.1 Add comprehensive test suite `tests/test_v3_orca_runtime.py` and `tests/test_v3_orca_parallel.py` covering recorded Orca JSON replay, 4-fault-point crash/idempotency, tamper/scope/failing-test rejection, cross-vendor blocking, `stop_unknown`/`worker-abandon` quarantine, coordinator detach/attach, parallel disjoint dispatch, overlapping-scope serialization, merge-queue conflict/regression eviction, structured messaging, Gate mirror, and effectiveness-first environment auto-activation.
- [x] 4.2 Verify `daemon.py` and `router.py` net line deltas ≤ 150 lines each and full `uv run pytest -q` regression passes.
- [x] 4.3 Run mandatory Codex (`codex exec -s read-only --ephemeral`) + `buro` dual review loop and clear all P0/P1 findings to zero (`VERDICT: APPROVED (0 P0/P1)` on both).
