## 1. Slice 1 · `kapi-spec` Anchor+Noise Filter & Cross-Repo Read-Only Review

- [x] 1.1 Extend `src/kapi/schema.py` (`SPEC_REVIEW_SCHEMA`) with optional `defect_type`, `anchor`, and `cross-repo-contract` category (100% backwards-compatible) + `to_codex_strict_schema`.
- [x] 1.2 Implement deterministic anchor & noise classification + deduplication + unanchored-critical escalation in `src/kapi/spec_pipeline.py::parse_spec_review` and `run_spec_fix_loop` (preserving review sidecar metadata for `spec_fix_run`).
- [x] 1.3 Add `--extra-repo` read-only mounting (`--add-dir`) in `src/kapi/engines.py`, `src/kapi/spec_pipeline.py`, and `src/kapi/cli.py` with content-sensitive pre/post immutability guards and unified `.kapi/workspace.toml` auto-discovery.
- [x] 1.4 Emit ready-to-run `kapi goal from-spec` / `kapi workspace --dir ... goal` command on clean `kapi-spec` completion and add comprehensive tests in `tests/test_v11_spec_hardening.py`.

## 2. Slice 2 · `kapi goal from-spec`, `.kapi/verify.toml`, `oracle_adapter` & `readonly_review`

- [x] 2.1 Implement `src/kapi/v3/verify_recipes.py` (`.kapi/verify.toml` parser, `argv` safe execution, auto-collected `protected_paths`, `requires_bin` + `argv[0]` preflight, Fail-Closed `infra_blocked`, UTF-8 60KB truncation, and auto-detection helper).
- [x] 2.2 Implement `src/kapi/v3/oracle_adapter.py` (`python -I <trusted_abs_script>` CWD-shadow-proof) and add honest `coverage_mode = "command_gate"` with mandatory `required_recipe_ids` to `src/kapi/v3/contracts.py` and `src/kapi/v3/oracle.py` (never fabricating per-scenario v2 checks).
- [x] 2.3 Implement `src/kapi/v3/readonly_review.py` (read-only sandboxed cross-vendor review over clean detached checkout(s) + read-only frozen specs with content-sensitive pre/post immutability checks, strict JSON schema validation, and shared `is_reviewer_eligible` wired into `host.py` / `daemon.py`).
- [x] 2.4 Implement `src/kapi/v3/from_spec.py` and wire `kapi goal from-spec` in `src/kapi/v3/cli_v3.py` (two-pass `tasks.md` DAG compiler with cycle/unresolved rejection & wave barriers, soft observability budget defaults, preflight, 1-screen preview / `--yes` / `--run` launch).
- [x] 2.5 Add comprehensive tests in `tests/test_v11_from_spec_and_recipes.py` (including real `daemon._run_independent_evidence_review` settlement test and CWD shadow-package attack test).

## 3. Slice 3 · Phase 3 Multi-Repo Workspace Coordinator (Arch A)

- [x] 3.1 Implement `src/kapi/v3/workspace.py` (`.kapi/workspace.toml` manifest + non-Git aggregator discovery + SQLite `workspace_goals` / `workspace_repo_goals` / `workspace_checkpoints` + two-phase launch + strict child final acceptance + isolated `[cross_repo]` recipes + cross-repo read-only verification + composite checkpoint & partial-promotion recovery state).
- [x] 3.2 Update `src/kapi/status.py` and `src/kapi/v3/cli_v3.py` so implicit `kapi status` works cleanly in non-Git multi-repo workspaces (0 `env_missing`, preserving explicit `--run-ts` / single-repo errors) and expose `kapi workspace {init,status,goal,verify,digest}`.
- [x] 3.3 Update `plugins/kapi/skills/kapi-goal/SKILL.md` and `plugins/kapi/commands/kapi-goal.md` with `from-spec` and multi-repo `workspace` workflows.
- [x] 3.4 Add real dual-repo integration tests in `tests/test_v11_workspace.py`.

## 4. Verification & Mandatory Dual Review

- [x] 4.1 Verify anti-bloat caps (`store.py +0 ≤ +100`, `daemon.py +87 ≤ +120`, `router.py +0 ≤ +50` net lines) and full regression suite pass (zero v1.1 regressions; `test ! -e ~/.spine`).
- [x] 4.2 Run mandatory Codex (`codex exec -s read-only --ephemeral`) + Buro dual review loop until BOTH return `VERDICT: APPROVED (0 P0/P1)` — BOTH Codex & Buro returned `VERDICT: APPROVED (0 P0/P1)` (including `codex-cli 0.179.0` deprecation warning tolerance, global MCP disabling, and `.kapi/config.toml` `[verify]` auto-adoption).
