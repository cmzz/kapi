## ADDED Requirements

### Requirement: Authoritative Idempotent Remote Submission Storage
Kapi MUST persist remote Goal submissions in a lazy-installed `remote_submissions` SQLite table with writer-version guards while preserving byte-for-byte `DDL_31` compatibility for legacy 3.1 databases.

#### Scenario: idempotent_replay_and_conflict_rejection
- WHEN a remote node accepts a submission with `(submission_id, payload_digest)` and later receives a retry with the identical `submission_id` and `payload_digest`
- THEN it returns the existing `goal_id` with `replayed: true` without creating a second Goal or worker dispatch
- AND WHEN a retry reuses `submission_id` with a different `payload_digest`
- THEN the remote node fails closed with a conflict error (HTTP 409 / `ConflictError`)

#### Scenario: legacy_ddl_31_preserved
- WHEN `KapiStore` opens a legacy 3.1 database read-only
- THEN `_SCHEMA_SQL` matches `DDL_31` byte-for-byte and no extra tables are created prior to a write transaction

### Requirement: True Scheduler Liveness Heartbeat and Capabilities Probe
Kapi MUST distinguish a live scheduling always-on daemon from an HTTP-only or stalled process before accepting remote Goal submissions.

#### Scenario: reject_http_only_or_stale_scheduler
- WHEN `probe` inspects a node running `--http-only` or whose scheduler heartbeat is missing or stale
- THEN `probe` reports `ready: false` with `remote_scheduler_not_running` and blocks remote submission fail-closed

#### Scenario: authenticated_node_capabilities_and_submit
- WHEN an authenticated client calls `GET /api/v1/node/capabilities` or `POST /api/v1/goals/submit` with valid Bearer token and `X-Kapi-Action: 1`
- THEN the server enforces constant-time Bearer auth, CSRF header, and idempotent submission fencing without leaking credentials

### Requirement: Exact Git Anchoring and Dual-Transport Remote Execution
Kapi MUST verify repository canonical identity, reject dirty worktrees fail-closed, sync exact `base_sha` via shared Git transfer ref or `git bundle`, and support `OrcaPairedTransport`, `SshTransport`, and `KapiHttpTransport` through a unified `RemoteNodeTransport` contract.

#### Scenario: dirty_worktree_and_same_name_collision_rejected
- WHEN the laptop has uncommitted modifications OR the destination directory has the same path name but a different `repo_canonical_key` or missing `base_sha`
- THEN submission fails closed before dispatching any remote worker

#### Scenario: bundle_roundtrip_and_dual_transport_parity
- WHEN a repository without a shared Git remote is submitted via `OrcaPairedTransport` or `SshTransport`
- THEN `base_sha` is transferred via `git bundle`, verified on the destination node, executed independently of laptop connectivity, and fetched back with verified checkpoint SHA matching
