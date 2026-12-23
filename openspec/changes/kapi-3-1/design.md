# Design: Kapi 3.1 — Outer-Loop Hardening & CLI Delegation

## 1. Responsibility Boundary (Kapi Outer Loop vs. CLI Inner Loop)

| Capability | Owner in Kapi 3.1 | Rationale |
| :--- | :--- | :--- |
| File search, edit/patch, shell tool loop, LSP, context compaction, KV-cache scheduling | **Host / External Professional CLI** (`codex`, `claude`, `opencode`, `dsh`) or frozen 3.0 HTTP baseline | Vendors iterate inner-loop coding runtimes continuously; Kapi avoids maintaining redundant compaction/spill/prompt-cache machinery. |
| Goal CAS state, task ready-queue, leases, crash reconciliation, budget reservation/settlement | **Kapi (`store.py`, `daemon.py`)** | Orthogonal to single-session hosts; survives chat closure and process crashes. |
| Hermetic candidate sealing (worktree `.git` pointer check + pre-commit tamper check + hermetic Git commit) | **Kapi (`daemon.py`)** | Decouples candidate capture from CLI sandboxes where `.git` is read-only (`codex --sandbox workspace-write`) while preventing `.husky` hook escapes and `.git` pointer hijacking. |
| Protected path & external Holdout SHA-256 integrity + authoritative `$KAPI_ORACLE_OUT` receipt | **Kapi (`oracle.py`)** | Worker never grades itself; missing JSON receipt fails closed (`missing_oracle_receipt`). |
| Cross-vendor tool-free Evidence Reviewer (`off` \| `milestone` \| `always`) | **Kapi (`daemon.py` + `router.py` `enable_tools=False`)** | Lease-fenced, grounded against actual bounded reviewer payload substrings, and fault-isolated (`defer` vs `reject`). |

## 2. Outer-Loop Safety Invariants (P0 / P1 Fixes)

1. **Authoritative Oracle Receipt (`oracle.py`)**:
   - `run_oracle(..., require_receipt=True)` (default `True`, with `allow_stdout_tag=False`) rejects exit-code-0 runs that fail to write valid JSON with boolean `passed` to `$KAPI_ORACLE_OUT` (`reason="missing_oracle_receipt"`).
2. **Lease-Fenced Evidence Review Settlement (`store.py`, `daemon.py`)**:
   - `settle_auxiliary_budget(..., verify_attempt=(attempt_id, verify_token))` requires `verify_attempt` whenever `evidence_review_record` or `oracle_receipt_record` is supplied, enforces `verify_attempt[0] == record_attempt_id`, and atomically checks that the reservation was not TTL-reclaimed and that exact attempt is still in `status='verifying'` with matching live `lease_token` and `lease_expires_at > now`.
   - If the verification lease expired or rotated via `claim_verifying_review_lease`: actual LLM review spend is settled idempotently into `budget_ledger`, **but the stale caller is barred from mutating `evidence_review_json` or `oracle_receipt_json` (`verdict_applied=False`)** and `_run_independent_evidence_review` returns `("defer", "verifier_review_lease_lost", ...)`.
3. **Grounded Evidence Approval & Infra-Fault `defer` (`daemon.py`, `store.py`)**:
   - An `approve` response requires: (a) non-empty `reason`, (b) `claims` list with ≥1 strictly `upheld` claim (`strict_upheld_claims >= 1`) and 0 `refuted` claims, and (c) every `upheld` / `partially-upheld` claim's `source_excerpt` must contain ≥6 non-whitespace chars and ≥2 alphanumeric chars and appear as a **contiguous** substring inside the exact bounded payload sent to the reviewer (`diff_stat`, `diff_excerpt` or unified-diff prefix-stripped `diff_excerpt`, `receipt_summary_json`). Scattered/reordered lines, hallucinated quotes, or trivial punctuation quotes fail closed as `verifier_ungrounded_claim_excerpt`.
   - Completed `oracle_receipt` is persisted before invoking `_run_independent_evidence_review` while `verify_token` is live, so pre-dispatch deferrals (e.g. review budget exhaustion) never re-run the deterministic Oracle on resume. All pre-dispatch and post-dispatch `defer` paths release `verify_token` via `release_verification_lease`.
   - Reviewer config errors or CLI unreadiness on in-flight verifying candidates escalate cleanly to `needs_human` (`verifier_review_config_error` / `verifier_review_unavailable`) without crashing multi-goal `run_daemon` or busy-spinning. Transport errors, timeouts, non-zero exit, or unparseable JSON increment `infra_failures`, return `action="verification_deferred"` without incrementing task `retry_count` or recording a `falsified_route`, and escalate after 3 consecutive failures to `needs_human` (`blocked_code="verifier_review_unavailable"`). Both `reconcile_goal` / `_promote_and_finalize` and `decide_approval` / `update_goal_phase` preserve paid candidates across nested pauses (`goal_revision <= orig_rev` at identical `base_commit`) and reset `defer` counters + align `goal_revision` upon human resume.

## 3. Budget Policy Tiering & Hermetic External CLI Sealing

1. **`budget_policy` (`hard` | `soft`) & Unmeasured CLI Accounting**:
   - Stored in `goals.budget_policy` (default `'hard'`, auto-migrated via `ALTER TABLE`). `profile_is_paid` checks `input_usd_per_1m`, `output_usd_per_1m`, and `cached_input_usd_per_1m`, and `estimate_max_reservation_usd` uses `max(input_usd_per_1m, cached_input_usd_per_1m)`.
   - `'hard'`: Permits `openai_compat` (per-turn worst-case pre-check), zero-rate `local` profiles, and `claude` (`--output-format json` + `--max-budget-usd`).
   - `'soft'`: Permits metered external CLIs (`codex`, `opencode`, `dsh`, `aider`, `claude`) under SQLite pre-dispatch reservation + wall-clock timeout + JSONL usage settlement + immediate `paused_budget` tripwire on measured overrun. Paid non-JSON CLIs (or JSON outputs lacking usage fields) return `actual_usd=None` (`min_known_cost=0.0`) so the ledger retains the reservation without fabricating fake overspend on verbose stdout.
   - Multi-provider aggregator CLIs (`is_aggregator_profile`: vendor or `cli_bin` basename in `{"opencode", "aider"}`) must pin a known canonical underlying model vendor (`--model <vendor>/<model>` or canonical `vendor`) before `assert_cross_vendor` or goal creation permits pairing.
2. **Hermetic Kapi-Controlled Candidate Commit Sealing (`_seal_uncommitted_worktree_candidate`)**:
   - Before running any host `git` command in an attempt worktree, `_verify_isolated_worktree_gitdir` verifies in pure Python that `wt/.git` is a regular non-symlink file whose `gitdir:` resolves strictly under `<common_git_dir>/worktrees/` and whose `HEAD` matches `ref: refs/heads/<attempt_branch>`.
   - Returns `(sealed_sha, tamper_err, transient_git_err)`: tampering fails closed immediately, whereas transient Git errors (e.g. `index.lock` contention) return `action="git_lookup_retry"`, preserving the paid worktree in `running` for reconciliation instead of discarding it as `no_changes_committed`.
   - If `HEAD == base_commit` and uncommitted files exist: `daemon` pre-checks `verify_protected_hashes` and blocks `.gitattributes` filter/diff driver injection, then stages and commits using `_git_hermetic_worktree` (`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_ATTR_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`, `-c core.hooksPath=/dev/null`, `-c core.fsmonitor=false`, `-c commit.gpgsign=false`, an isolated commit identity, `--no-verify`).
3. **CLI Billing & Multi-Host Skill (`router.py`, `skills/kapi-goal/SKILL.md`)**:
   - Built-in `codex` uses `("exec", "--json", "--sandbox", "workspace-write", "-")` and `claude` uses `("-p", "--output-format", "json")`; `_extract_cli_billing` discounts `cached_input_tokens` / `cache_read_input_tokens` via `cached_input_usd_per_1m` and safely passes through proxy and CLI auth env vars.
   - `plugins/kapi/skills/kapi-goal/SKILL.md` provides isolated `Codex` and `Kimi` host adapter mappings conforming to `test_codex_plugin.py` and `test_kimi_plugin.py`.
