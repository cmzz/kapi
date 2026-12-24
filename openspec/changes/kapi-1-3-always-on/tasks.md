## 1. Slice 1 · SQLite Transactional Outbox & Revision-Fenced Approvals

- [x] 1.1 Add `notification_outbox` table, idempotent SQLite outbox triggers (`trg_outbox_approval_insert`, `trg_outbox_goal_phase`), `human_approvals.decision_idempotency_key` migration, atomic `expected_revision` + `idempotency_key` fencing in `KapiStore.decide_approval()`, and lease-fenced outbox helpers (`claim_due_notifications`, `mark_notification_sent`, `mark_notification_retry`, `list_notifications`) in `src/kapi/v3/store.py`; add unit tests in `tests/test_v130_outbox_and_approvals.py`.

## 2. Slice 2 · Zero-Dependency Outbound Notifications & Heartbeat

- [x] 1.2 Implement `src/kapi/v3/notifications.py` (`NotifyConfig`, URL validation, secret redaction, `ntfy` / Lark HMAC-SHA256 / generic HMAC webhook adapters, `drain_outbox` with coalescing & exponential backoff, `HeartbeatMonitor` Dead Man's Switch) and hook non-blocking outbox drain + heartbeat into `src/kapi/v3/daemon.py::run_daemon`; add unit tests in `tests/test_v130_notifications.py`. depends_on: 1.1

## 3. Slice 3 · Authenticated Mobile Mission Control & Remote Approval API

- [x] 1.3 Implement `src/kapi/v3/control_plane.py` (`validate_bind_host`, `0600` token manager, constant-time Bearer auth, CSRF & security headers, budget bump caps, mobile-responsive zero-CDN UI with Trusted vs Untrusted visual boundary, JSON APIs `/health`, `/api/goals`, `/api/goals/<id>/digest`, `/api/approvals`, `/api/outbox`, `/api/approvals/<id>/decide`, `/api/goals/<id>/pause`, `/api/goals/<id>/resume`) and add `"mobile"` to `HOST_CHOICES` in `src/kapi/v3/host.py`; add integration tests in `tests/test_v130_control_plane.py`. depends_on: 1.1

## 4. Slice 4 · Always-On Mac Mini Service, Single-Instance Lock & CLI Wiring

- [x] 1.4 Implement `src/kapi/v3/always_on.py` (`DaemonLock` via `fcntl.flock`, Mac Mini `launchd` plist renderer/installer using `plistlib` with zero embedded secrets, `systemd` & `docker-compose` template renderers, `run_always_on_server`), wire `kapi serve`, `kapi notify`, `kapi service`, and `DaemonLock` into `src/kapi/v3/cli_v3.py`, update `docs/roadmap.md`, and add tests in `tests/test_v130_always_on_and_cli.py`. depends_on: 1.2, 1.3

## 5. Slice 5 · Host-Native Subagent / Swarm Driver Mode

- [x] 1.5 Implement `src/kapi/v3/host_driver.py` (`list_ready_tasks`, `checkout_task`, `heartbeat_attempt`, `submit_attempt`, `abort_attempt`), register `host_native` backend in `src/kapi/v3/external_backend.py`, wire `kapi task {next,checkout,heartbeat,submit,abort}` in `src/kapi/v3/cli_v3.py`, add runtime-verified `--allow-kapi-source-edits` guard in `contracts.py`, update `plugins/kapi/commands/kapi-goal.md`, and add end-to-end parallel Merge Queue tests in `tests/test_v130_host_driver.py`.
