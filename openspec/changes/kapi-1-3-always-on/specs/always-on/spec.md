## ADDED Requirements

### Requirement: Transactional Outbox for durable Goal and Approval notifications
The system SHALL durably enqueue notification outbox records inside the same SQLite ACID transaction whenever a pending human approval is created or a Goal transitions to a terminal or blocked phase (`verified`, `aborted`, `needs_human`, `paused_budget`, `blocked`, `awaiting_coordinator`).

#### Scenario: Enqueue outbox record atomically with approval creation and recover after outage
- **WHEN** `pause_with_approval` transitions a Goal to `needs_human` with a pending approval
- **THEN** the system MUST commit an outbox record with a unique `dedupe_key` in the same SQLite transaction, retry with exponential backoff on outbound network failure, and deliver the notification upon network recovery without losing the alert

### Requirement: Revision-fenced and idempotent approval decisions inside KapiStore
The system SHALL enforce `expected_revision` and optional `idempotency_key` atomically inside `KapiStore.decide_approval()` so no CLI or remote HTTP caller can approve stale Goal state or double-apply budget or round increments on retried clicks.

#### Scenario: Reject stale revision and replay idempotent approval without double budget top-up
- **WHEN** a caller invokes `decide_approval` with an outdated `expected_revision`, OR retries an already-decided approval with the same `idempotency_key` and `decision`
- **THEN** stale revisions MUST raise `ConflictError`, and matching idempotent replays MUST return the already-decided approval without re-applying `add_total_budget_usd`, `add_daily_budget_usd`, or `add_max_rounds`

### Requirement: Zero-dependency outbound notifications and external Dead Man's Switch heartbeat
The system SHALL deliver outbox events using Python standard library HTTP adapters to `ntfy`, Lark (Feishu) HMAC-signed webhooks, and generic HMAC-signed webhooks, and support periodic external heartbeat pings from the always-on daemon loop without crashing scheduling on network errors.

#### Scenario: Deliver ntfy and signed Lark notifications with secret redaction
- **WHEN** `drain_outbox` runs with `ntfy` and HMAC-signed Lark webhook endpoints configured
- **THEN** the system MUST send properly signed requests containing redacted trusted metadata (never exposing tokens or secrets in URLs or logs) and mark delivered outbox rows `sent` under lease fencing

### Requirement: Authenticated mobile-first Control Plane with Zero-Trust network binding
The system SHALL provide a zero-CDN mobile-friendly Mission Control HTTP server that requires constant-time Bearer token authentication on all `/api/*` endpoints, refuses public or wildcard (`0.0.0.0`/`::`) binding by default, enforces CSRF headers and remote budget bump caps, and visually separates Trusted Kapi State from Untrusted Worker Context.

#### Scenario: Block unauthenticated and wildcard bindings while supporting safe mobile approval
- **WHEN** the Control Plane server receives unauthenticated API calls, a default `0.0.0.0` bind request, or a mobile approval POST with stale `expected_revision`
- **THEN** unauthenticated API calls MUST return `401`, default wildcard binding MUST be refused with `ValueError`, stale-revision approvals MUST return `409`, and valid authenticated approvals with `X-Kapi-Action: 1` MUST succeed and replay idempotently

### Requirement: Always-on Mac Mini service management and single-instance daemon locking
The system SHALL prevent concurrent daemons from colliding on the same SQLite database via an OS-level `fcntl.flock` lock (`DaemonLock`), and provide zero-dependency Mac Mini `launchd` plist generation/installation (plus `systemd` and `docker-compose` templates) without embedding plaintext secrets in service manifests.

#### Scenario: Enforce single-instance daemon lock and generate secret-free Mac Mini launchd plist
- **WHEN** two processes attempt to acquire `DaemonLock` on the same DB directory, OR a user renders a Mac Mini `launchd` plist via `kapi service render --target launchd`
- **THEN** the second lock acquisition MUST fail fast with `DaemonAlreadyRunningError`, and the rendered plist MUST be valid XML with `KeepAlive=True` and zero embedded Bearer tokens or webhook secrets
