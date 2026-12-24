# Design: Kapi v1.1 Architecture

## Architectural Decisions (Buro + Codex Jointly Audited)

1. **Honest Verification Tiers (`strict_v2` vs `command_gate`)**:
   - Never fabricate per-scenario v2 `checks` from a single test suite exit code.
   - `command_gate` contracts retain full Zero-Trust isolation: clean detached worktree, SHA-256 `protected_paths` (auto-including `.kapi/verify.toml` and referenced scripts), AST test-tampering checks, `write_scopes` enforcement, and structured receipts with SHA-256 evidence hashes.
   - Scenario coverage in `command_gate` mode is verified honestly via cross-vendor Read-Only Sandboxed Review (`readonly_review.py`).

2. **Arch A Multi-Repo Workspace Coordinator (`workspace.py`)**:
   - Keeps single-repo `store.py` / `daemon.py` / `merge_queue_v3.py` intact (massive blast-radius containment).
   - Each repository runs a standard v3 Goal with its own isolated worktrees, Orca workers, and serial Merge Queue.
   - Workspace Coordinator persists composite state in `<workspace>/.kapi/workspace.db` (or `~/.kapi/v3/workspaces/<hash>/workspace.db`), mounts immutable detached checkouts for all repos `{repo_key -> candidate_sha}` simultaneously read-only, runs `[cross_repo]` recipes + Cross-Repo Read-Only Sandboxed Review, and records Composite Checkpoints only when all child repos and cross-repo gates pass.

3. **Effectiveness & Outcome First**:
   - Cost tracking is an observability ledger + high-ceiling runaway circuit-breaker (`budget_policy = "soft"` default for `from-spec` / Orca / Workspace), never micro-blocking high-signal reasoning or cross-repo verification.
   - Anti-bloat caps enforced across `store.py` (≤ +100), `daemon.py` (≤ +120), `router.py` (≤ +50).
