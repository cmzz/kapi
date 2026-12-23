# Kapi 1.0.1

1.0.1 finishes the rename that 1.0.0 started (Kapi was developed as Agent Spine before 1.0, upstream [winewei/agent-spine](https://github.com/winewei/agent-spine)). All new data on disk, in Git and in the database now uses Kapi names. Data written by 1.0.0 and earlier keeps working without migration.

## Storage rename

| Kind | 1.0.0 and earlier (read as fallback) | 1.0.1 (all new data) |
| --- | --- | --- |
| Data dir | `~/.spine/` | `~/.kapi/` |
| Run worktrees | `~/.spine/worktrees/` | `~/.kapi/worktrees/` |
| Goal attempt worktrees | `~/.spine/v3-worktrees/` | `~/.kapi/v3-worktrees/` |
| Goal database | `~/.spine/v3/<repo>/spine-v3.db` | `~/.kapi/v3/<repo>/kapi-v3.db` |
| Tool registry | `~/.spine/v3/registry/` | `~/.kapi/v3/registry/` |
| Run / per-change branches | `spine/<run_ts>[/<change>]` | `kapi/<run_ts>[/<change>]` |
| Goal / attempt branches | `spine-v3/…`, `spine-v3-att/…` | `kapi-v3/…`, `kapi-v3-att/…` |
| run.json / plan-state / finalize key | `spine_branch` | `kapi_branch` |
| SQLite writer-guard functions | `spine_writer_version()`, `spine_series_writer()` | `kapi_writer_version()`, `kapi_series_writer()` |
| Built-in evaluation receipt protocol | `spine-5-builtin-eval-v3` | `kapi-5-builtin-eval-v3` |
| Contract snapshot in candidate worktrees | `.spine-spec/` | `.kapi-spec/` |
| Checker runtime id | `npc.integer-rules.v1` | `kapi.integer-rules.v1` |
| Environment variables | `SPINE_*` (e.g. `SPINE_DB_PATH`, `SPINE_ORACLE_OUT`) | `KAPI_*` |
| Temp dir prefixes, commit identities, commit prefix | `spine-…`, `SpineDaemon`, `chore(spine):` | `kapi-…`, `KapiDaemon`, `chore(kapi):` |
| Python API | `kapi.v3.store.SpineStore` | `kapi.v3.store.KapiStore` |

## Compatibility

- **Branches**: `kapi init` resume and `kapi clean` scan both `kapi/*` and `spine/*`. A crashed 1.0.0 run is resumed on its original branch; its per-change branches created after the upgrade use `kapi/`.
- **Directories**: new worktrees are created under `~/.kapi/`. Existing worktrees are found through `git worktree list`, wherever they live. `--auto` also authorizes `~/.spine/worktrees` when it exists.
- **Goal database**: if `~/.kapi/v3/<repo>/kapi-v3.db` does not exist, Kapi opens the legacy file in place (`~/.kapi/v3/<repo>/spine-v3.db`, then `~/.spine/v3/<repo>/spine-v3.db`). Nothing is copied or moved automatically. On first open, the writer-guard triggers are recreated with the new function names inside the existing `BEGIN IMMEDIATE` migration transaction; a failure rolls back to the original triggers. After that, a 1.0.0 process can no longer write to that database (stop old daemons before upgrading).
- **Persisted values**: `spine_branch` is read when `kapi_branch` is absent; `spine-5-builtin-eval-*` receipts are accepted; a checker digest previewed before 1.0.1 still confirms. New writes use only the new names.
- **Environment**: `SPINE_*` (and the pre-1.0 `NPC_*`) variables are mirrored to `KAPI_*` when the new name is not set. Oracle judges receive both `KAPI_ORACLE_*` / `KAPI_HOLDOUT_DIR` and the legacy `SPINE_*` spellings, so judges written for 1.0.0 keep working.
- Every legacy name is defined once in `src/kapi/_legacy.py`.

## Optional migration: `kapi migrate-legacy`

`kapi migrate-legacy` prints a plan (dry-run). `kapi migrate-legacy --apply`, run with daemons stopped:

1. moves every entry of `~/.spine/` into `~/.kapi/` (merging directories entry by entry, never overwriting; legacy-prefixed file names such as `npc-budget-override.toml` become `kapi-budget-override.toml`);
2. renames `spine-v3.db` (with `-wal`/`-shm`) to `kapi-v3.db` after an exclusive SQLite lock proves it is idle;
3. rewrites `attempts.worktree_path` and `goals.holdout_dir` from `~/.spine/` to `~/.kapi/`;
4. runs `git worktree repair` in every moved worktree;
5. lists remaining `spine/*` branches (optional to rename; Kapi finds them either way).

Run worktrees of unfinished `kapi init` runs (`~/.spine/worktrees/` not empty) are left in place; finish or `kapi clean` them first. A plain `mv ~/.spine ~/.kapi` also keeps finished goals readable, but in-flight attempts need the stored paths rewritten and `git worktree repair`, which the command does.

## Other changes

- The `npc` console-script alias is removed; only `kapi` is installed. `<repo>/.npc/`, `~/.config/npc/` and `NPC_*` are still read as fallbacks.
- History documents (`docs/history/`) and OpenSpec change proposals (`openspec/changes/`) use the Kapi names; directories such as `openspec/changes/spine-3-2` are now `openspec/changes/kapi-3-2`.
- The native Antigravity bundle built by `scripts/build_goal_plugin.py` now ships a logo.

[Install and upgrade](../INSTALL.md) · [1.0.0 release notes](release-1.0.0.md) · [Roadmap](roadmap.md)
