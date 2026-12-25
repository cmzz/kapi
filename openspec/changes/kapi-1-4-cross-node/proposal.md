# Kapi 1.4.0 — Cross-Node Remote Goal Submission & Always-On Execution (`OrcaPairedTransport` + `SshTransport` + `KapiHttpTransport`)

## Why
Kapi `v1.3.x` delivered zero-dependency always-on Mac Mini execution (`kapi serve` / `kapi service`), Transactional Outbox push (`ntfy` / Lark / HMAC), authenticated Mobile Mission Control, and Host-Native Subagent orchestration — yet launching a Goal from a laptop still binds the SQLite state machine, worktrees, and verification loop to the laptop itself. Closing the laptop lid halts scheduling, sealing, and verification.

Naively switching `orca_client.py` from `--environment local` to `--environment <paired-server>` fails fundamentally:
1. Laptop lid-close still suspends local Kapi scheduling, lease renewal, and verification.
2. Remote Orca worktrees live on the destination machine's filesystem, causing local sealing/Oracle blindness or silent collisions with identically named directories at different SHAs.
3. Unstaged `.kapi-spec/` snapshots, local OAuth/Keychain drift, and single-host `fcntl.flock` SQLite locks cannot survive split-brain execution across two machines.

`v1.4.0` solves true anti-lid-close cross-node execution with **zero new external dependencies** (pure Python stdlib + Git + existing Kapi `v1.3.1` single-writer SQLite):
- Keep the **entire authoritative control plane** (SQLite WAL, Git worktrees, `$KAPI_SCRATCH_DIR`, Seal, Independent Oracle, Cross-Vendor Review, Merge Queue, Outbox, Mobile Mission Control) **co-located on the always-on destination node** (e.g. Mac Mini).
- Introduce a thin, harness-agnostic `RemoteNodeTransport` (`src/kapi/v3/remote_node.py`) with **Orca Paired Server as Transport #1 (`OrcaPairedTransport`)**, **OpenSSH over Tailscale (`SshTransport`)**, and **authenticated Kapi HTTP (`KapiHttpTransport`)**, so **all harnesses (Orca, AGY, Codex, Claude Code, T3)** inherit cross-node lid-close continuity without coupling to experimental vendor protocols.

## Non-Goals
- No rewriting `src/kapi/v3/orca_client.py` to remote `--environment` worktree paths (stays pinned to `local`).
- No SQLite replication, network-mounted SQLite, or dual-writer split-brain authority.
- No live hot-migration of mid-flight active Goals in `v1.4.0` (deferred to `v1.4.1`).
- No coupling to experimental `codex exec-server` / `remote-control` or proprietary vendor handoff buses.
- No breaking changes to `DDL_31` migration hashes, `WRITER_VERSION`, or existing `v1.3.1` tests.

## Impact
- `src/kapi/v3/store.py`: lazy-installed `remote_submissions` table (+ writer-version triggers inside `_tx()`, preserving `_SCHEMA_SQL` == `DDL_31`) with transactional `record_remote_submission` / `get_remote_submission` / `list_remote_submissions`.
- `src/kapi/v3/always_on.py`: atomic scheduler heartbeat file (`write_scheduler_heartbeat`, `read_scheduler_heartbeat`) refreshed by `run_always_on_server` and `run_daemon` to prevent `/health`-only false readiness.
- `src/kapi/v3/control_plane.py`: authenticated `GET /api/v1/node/capabilities` and idempotent `POST /api/v1/goals/submit` (reusing Bearer + `X-Kapi-Action: 1` + Tailscale/RFC1918 bind guards).
- `src/kapi/v3/remote_node.py`: new standalone module implementing `~/.kapi/nodes.toml` registry (env-var token refs only), `~/.kapi/remote-receipts.json` read-only laptop tracker, Git dirty-tree guard + `repo_canonical_key` + `base_sha` verification + `refs/kapi-transfer/` push & `git bundle` fallback + verified result `fetch`, `RemoteNodeTransport` 6-verb contract (`OrcaPairedTransport`, `SshTransport`, `KapiHttpTransport`), and server-side `remote_probe` / `remote_accept` / `remote_status` / `remote_cancel` / `remote_export_bundle`.
- `src/kapi/v3/cli_v3.py`, `src/kapi/v3/from_spec.py`, `plugins/kapi/commands/kapi-goal.md`, `docs/roadmap.md`: CLI commands `kapi node {add,list,probe,rm}`, `kapi remote {probe,accept,status,cancel,export-bundle}`, `kapi goal from-spec --node <name>`, `kapi goal status --node <name>`, `kapi goal fetch --node <name>`, `kapi goal remote-list`.
