# Kapi 1.3.0 — Tier 1 Always-On Mac Mini Host, Transactional Outbox Push & Mobile Approval Control Plane

## Why
Users running overnight or multi-hour Kapi Goals on a laptop lose execution continuity whenever the laptop lid closes, and have no reliable mobile alert or remote approval loop when a Goal pauses in `needs_human`, `paused_budget`, `blocked`, or reaches `verified`.

Rather than rewriting Kapi's 5,268-line SQLite `BEGIN IMMEDIATE` state machine to PostgreSQL 17 (which would break Kapi's zero-dependency single-file SQLite moat and risk financial/CAS invariants), Tier 1 solves **100% of anti-lid-close + 24×7 mobile takeover** using **zero new external dependencies** (pure Python stdlib):
1. Move the single-writer SQLite brain onto an always-on host (primarily Mac Mini via `launchd`, plus Linux `systemd` / Docker Compose templates) with single-instance lock protection and external Dead Man's Switch heartbeats.
2. Persist all alertable transitions (`human_approvals` creation + terminal/blocked goal phases) atomically via a SQLite Transactional Outbox (`notification_outbox`) drained to `ntfy`, Lark (Feishu) webhooks, and generic HMAC webhooks with exponential backoff and zero dropped alerts on network outages.
3. Evolve Mission Control into an authenticated, mobile-first HTTP control plane (Tailscale/private-network safe, Bearer token + constant-time `hmac.compare_digest` + CSRF header + `expected_revision` & idempotent approval fencing directly inside `KapiStore.decide_approval()`).

## Non-Goals
- No PostgreSQL / Redis / external message broker dependency (strictly 0 new third-party dependencies).
- No unauthenticated `0.0.0.0` binding or cookie-only remote mutations.
- No cross-machine remote worker execution or Orca `--environment <remote>` rewrite in Tier 1 (tracked in Tier 2 of `docs/roadmap.md`).
- No breaking changes to existing `WRITER_VERSION`, legacy SQLite migrations, or `tests/test_v3_*` / `tests/test_v11*` / `tests/test_v120*`.

## Impact
- `src/kapi/v3/store.py`: surgical addition of `notification_outbox` table + ACID triggers, `decision_idempotency_key` migration, `expected_revision` + `idempotency_key` enforcement in `KapiStore.decide_approval()`, and lease-fenced outbox claim/mark/retry helpers.
- `src/kapi/v3/notifications.py`: new 0-dep outbox delivery module (`ntfy`, Lark webhook with HMAC-SHA256 signing, generic HMAC webhook, Dead Man's Switch heartbeat).
- `src/kapi/v3/control_plane.py`: new 0-dep authenticated mobile-first Mission Control & Remote Approval HTTP server.
- `src/kapi/v3/always_on.py`: new 0-dep single-instance `DaemonLock` (`fcntl.flock`), Mac Mini `launchd` plist generator/installer (`plistlib`), optional `systemd` / `docker-compose` template renderers, and unified `run_always_on_server`.
- `src/kapi/v3/host.py`, `src/kapi/v3/daemon.py`, `src/kapi/v3/cli_v3.py`, `docs/roadmap.md`: minimal wiring for `"mobile"` host, non-blocking outbox drain + heartbeat in `run_daemon`, and `kapi serve` / `kapi notify` / `kapi service` CLI commands.
