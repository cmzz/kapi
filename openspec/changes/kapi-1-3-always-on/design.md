# Design — Kapi 1.3.0 Tier 1 Always-On & Mobile Control Plane (Zero External Dependencies)

## Core Zero-Trust & Anti-Bloat Invariants
1. **Zero new third-party dependencies**: Use ONLY Python standard library (`sqlite3`, `urllib.request`, `http.server`, `hmac`, `hashlib`, `base64`, `secrets`, `ipaddress`, `fcntl`, `plistlib`, `tomllib`, `threading`, `json`).
2. **Keep `store.py` surgical**: Do NOT modify `policy.WRITER_VERSION` or rewrite existing tables. Add `notification_outbox` via `CREATE TABLE IF NOT EXISTS` and `human_approvals.decision_idempotency_key` via idempotent `ALTER TABLE` inside `_init_db()`.
3. **ACID Transactional Outbox**: Install two idempotent SQLite triggers in `_init_db()`:
   - `trg_outbox_approval_insert AFTER INSERT ON human_approvals WHEN NEW.status = 'pending'`: inserts `dedupe_key = 'approval:' || NEW.approval_id`, `event_kind = 'approval.pending'`, safe structured JSON payload (NO raw secrets or untrusted worker dumps).
   - `trg_outbox_goal_phase AFTER UPDATE OF phase ON goals WHEN NEW.phase != OLD.phase AND NEW.phase IN ('verified', 'aborted', 'needs_human', 'paused_budget', 'blocked', 'awaiting_coordinator')`: inserts `dedupe_key = 'phase:' || NEW.goal_id || ':' || NEW.revision || ':' || NEW.phase`, `event_kind = 'goal.' || NEW.phase`.
   - Outbox delivery uses `claim_due_notifications(limit, lease_sec, now_ts)` (atomic `BEGIN IMMEDIATE` rotating `lease_token`, picking `pending` due rows OR expired `sending` rows) and lease-fenced `mark_notification_sent(outbox_id, lease_token=...)` / `mark_notification_retry(outbox_id, lease_token=..., error=..., retry_delay_sec=..., max_attempts=12)`.
4. **Revision-Fenced & Idempotent `KapiStore.decide_approval()`**:
   - Signature extension (100% backwards-compatible defaults):
     `decide_approval(self, approval_id: str, *, decision: str, note: str = "", resume_goal: bool = False, add_total_budget_usd: float = 0.0, add_daily_budget_usd: float = 0.0, add_max_rounds: int = 0, retry_failed_tasks: bool = False, expected_revision: int | None = None, idempotency_key: str | None = None) -> dict[str, Any]`
   - Inside `with self._tx() as conn:`:
     - If `row["status"] != "pending"`: if `idempotency_key` is non-empty AND matches `row["decision_idempotency_key"]` AND `row["status"] == decision`, return the already-decided approval idempotently WITHOUT touching budgets, rounds, or goal phase! Otherwise raise `ConflictError`.
     - If `expected_revision is not None`: verify `int(orig_goal_row["revision"]) == int(expected_revision)`, else raise `ConflictError("stale approval revision")`.
     - Persist `decision_idempotency_key` on `UPDATE human_approvals`.
5. **Notification Adapters (`src/kapi/v3/notifications.py`)**:
   - `NotifyConfig` dataclass loaded from `~/.kapi/notify.toml` (optional) + env vars (`KAPI_NTFY_URL`, `KAPI_NTFY_TOKEN`, `KAPI_LARK_WEBHOOK_URL`, `KAPI_LARK_WEBHOOK_SECRET`, `KAPI_WEBHOOK_URL`, `KAPI_WEBHOOK_SECRET`, `KAPI_CONTROL_PLANE_URL`, `KAPI_HEARTBEAT_URL`, `KAPI_HEARTBEAT_INTERVAL_SEC`).
   - Validate all outbound URLs strictly (`http://` or `https://` with non-empty host); NEVER include auth tokens in query strings or persisted DB/outbox/error strings; redact all text via `oracle._redact`.
   - `send_ntfy(cfg, event, *, opener=...)`: HTTP POST to `ntfy_url` with `Title`, `Priority`, `Tags`, optional `Authorization: Bearer <token>`, optional `Click: <control_plane_url>` (no token in URL!).
   - `send_lark_webhook(cfg, event, *, opener=...)`: Feishu/Lark custom bot interactive card/post JSON; when `lark_webhook_secret` is set, include `timestamp` (str unix seconds) and `sign = base64(hmac_sha256(f"{ts}\n{secret}".encode(), b"").digest())`.
   - `send_generic_webhook(cfg, event, *, opener=...)`: JSON POST with `X-Kapi-Event-Id` and optional `X-Kapi-Signature-256: sha256=<hex>`.
   - `drain_outbox(store, cfg, *, opener=..., limit=20)`: claims due rows; if no channels are configured, returns cleanly without consuming/dropping rows (or skips claiming when `not cfg.has_channels()` so rows wait until channels are configured!); coalesces redundant bare `goal.needs_human`/`goal.paused_budget` when an `approval.pending` for the same `goal_id` is delivered in the same batch; retries with exponential backoff `min(300.0, 5.0 * (2 ** max(0, attempts - 1)))`.
   - `HeartbeatMonitor` + `send_heartbeat(cfg, *, opener=...)`: sends lightweight periodic ping every `heartbeat_interval_sec` (default 60s), swallowing network errors cleanly.
6. **Authenticated Mobile Control Plane (`src/kapi/v3/control_plane.py`)**:
   - `validate_bind_host(host: str, *, token: str | None, allow_unsafe_bind: bool = False) -> None`:
     - Loopback (`127.0.0.1`, `localhost`, `::1`): always allowed (token still required for API/mutations; minimum 24 chars).
     - Private / Tailscale IP (`100.64.0.0/10`, RFC1918 `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`): allowed ONLY with valid strong token (`len >= 24`).
     - Wildcard (`0.0.0.0`, `::`) or public routable IP: REFUSED with `ValueError("refusing_public_or_wildcard_bind")` unless `allow_unsafe_bind=True` AND strong token (`len >= 24`).
   - `load_or_create_token(path: Path | None = None, *, create: bool = False) -> str`: defaults to `~/.kapi/control-plane.token` created with `0o600` (`secrets.token_hex(32)`).
   - Security headers on every response: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'`.
   - Constant-time auth (`hmac.compare_digest`) via `Authorization: Bearer <token>` on ALL `/api/*` endpoints; `GET /health` returns ONLY `{"ok": true, "version": __version__}`.
   - All `POST /api/*` routes require `Content-Type: application/json`, `X-Kapi-Action: 1`, body size `<= 65536` bytes, and integer `expected_revision` (returns `400` if missing/invalid, `401` if unauthenticated, `404` if not found, `409` on `ConflictError`).
   - `POST /api/approvals/<approval_id>/decide` enforces `0 <= add_total_budget_usd <= max_remote_budget_bump_usd` and `0 <= add_daily_budget_usd <= max_remote_budget_bump_usd` (default `200.0`), calls `HostStore(store.db_path, host="mobile", approval_id=approval_id, revision=expected_revision).decide_approval(..., expected_revision=expected_revision, idempotency_key=idempotency_key)` (with idempotent replay support even when already decided with the SAME `idempotency_key`!), and resolves mirrored Orca gate if present.
   - `GET /` serves a zero-CDN mobile-responsive HTML/CSS/JS UI that stores the token ONLY in `sessionStorage`, clearly separates **Trusted Kapi State** from **Untrusted Worker Context**, and offers one-tap Approve & Resume / Reject / Pause / Resume actions.
   - Add `"mobile"` to `HOST_CHOICES` in `src/kapi/v3/host.py`.
7. **Always-On Mac Mini Service & Single-Instance Lock (`src/kapi/v3/always_on.py` + `cli_v3.py`)**:
   - `DaemonLock(db_path: Path)`: context manager using `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` on `<db_dir>/kapi-daemon.lock`; raises `DaemonAlreadyRunningError` if locked by another process.
   - `render_launchd_plist(...) -> bytes`: stdlib `plistlib.dumps`, `Label = f"com.kapi.daemon.{slug}"`, `KeepAlive = True`, `RunAtLoad = True`, `ThrottleInterval = 10`, invokes `kapi serve --db <db> ...`, logs to `~/.kapi/logs/`, NEVER writes tokens or webhook secrets into the plist!
   - `install_launchd_service` / `uninstall_launchd_service` / `launchd_service_status` (clean testable helpers accepting custom `launch_agents_dir` and `runner` so unit tests never touch user's real `~/Library/LaunchAgents`).
   - `render_systemd_unit(...) -> str` & `render_docker_compose(...) -> str`.
   - CLI commands in `src/kapi/v3/cli_v3.py`:
     - `kapi serve` (`--db`, `--bind`, `--port`, `--token`, `--token-file`, `--init-token`, `--no-daemon`, `--poll-sec`, `--allow-unsafe-bind`, `--max-budget-bump-usd`)
     - `kapi notify {test,status,drain}`
     - `kapi service {render,install,uninstall,status}` (`--target launchd|systemd|docker-compose`, `--label`, `--db`, `--bind`, `--port`, `--no-control-plane`)
   - Update `docs/roadmap.md` to record Tier 1 (v1.3.0), Tier 2 (on-demand cross-machine / Orca remote), and Tier 3 (PG 17 trigger criteria).
