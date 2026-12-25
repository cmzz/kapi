# Design: Kapi 1.4.0 Cross-Node Remote Goal Submission & Execution

## 1. Architecture Overview
- **Single Authoritative Control Plane**: Each remote Goal is owned exclusively by the destination always-on node's local SQLite WAL database (`KapiStore`). The initiating laptop persists only a read-only local receipt (`~/.kapi/remote-receipts.json`) and cannot run local `daemon` ticks or promote commits for a remote Goal.
- **Zero-Dependency Thin Transport Layer (`src/kapi/v3/remote_node.py`)**:
  - 6 verbs: `probe`, `sync_repo`, `submit_goal`, `status`, `cancel`, `fetch_result`.
  - **T1 `OrcaPairedTransport`**: Discovers paired server via `orca environment list --json` and executes remote `kapi remote ...` bootstrap/query commands via `orca terminal create --environment <env> ...` / structured Orca CLI transport without mutating `orca_client.py` (`--environment local` stays intact).
  - **T2 `SshTransport`**: Executes `kapi remote ...` over OpenSSH (`ssh -o BatchMode=yes -o ConnectTimeout=10`) with stdin JSON/bundle piping (works over Tailscale `100.x` or LAN without requiring macOS Tailscale SSH server).
  - **T3 `KapiHttpTransport`**: Talks directly to a running `kapi serve` instance via `GET /api/v1/node/capabilities`, `POST /api/v1/goals/submit`, `GET /api/goals`, `POST /api/goals/<id>/pause`.

## 2. Idempotency, Anti-Split-Brain & DDL_31 Preservation
- `remote_submissions` table is installed lazily in `KapiStore._tx()` via `_ensure_remote_tables_in_conn(conn)` (alongside writer-version guard triggers), leaving `_SCHEMA_SQL` byte-for-byte identical to `DDL_31`.
- Every submission carries a deterministic `submission_id` and SHA-256 `payload_digest` over canonicalized `(repo_canonical_key, base_sha, change, generator, verifier, budget_policy, remote_runtime, verify_config, test_cmd, write_scopes)`.
- Replay with identical `(submission_id, payload_digest)` returns the original `goal_id` (`replayed=True`) with zero duplicate Goals or worker dispatches. Conflicting `payload_digest` on the same `submission_id` raises `ConflictError` (HTTP 409).

## 3. Exact Git Integrity & Collision Prevention
- **Fail-Closed Dirty Check**: Submitting from a dirty local worktree fails immediately with `dirty_worktree_refused` (unless explicitly clean at `base_sha`).
- **Repo Canonical Identity**: Both laptop and destination compute normalized `repo_canonical_key` (normalized `origin` URL or root commit SHA fallback). If destination `remote_repo_root` exists with a different `repo_canonical_key` or mismatched `base_sha`, `probe`/`accept` fails closed (`repo_identity_mismatch` / `base_sha_mismatch`).
- **Dual Transfer Path**:
  1. Shared Git remote: push `base_sha` to `refs/kapi-transfer/<submission_id>`, remote fetches and verifies `git rev-parse` == `base_sha`.
  2. No shared remote: `git bundle create` → stream to remote → `git fetch <bundle>` → verify `base_sha` → delete temp bundle.
- **Result Pull-Back (`fetch_result`)**: Fetch verified `goal_branch` commit from shared remote or via `kapi remote export-bundle`, asserting fetched SHA matches remote verified checkpoint commit SHA before creating local ref `refs/kapi-remote/<node>/<goal_id>`.

## 4. Real Readiness Probe (No `/health` False Positives)
- `always_on.write_scheduler_heartbeat(db_path, mode=..., active_goals=...)` atomically writes `<db_dir>/<db_stem>.heartbeat.json` on each tick of `run_always_on_server` / `run_daemon`.
- `remote_probe` verifies: (1) scheduler heartbeat age ≤ `max_stale_sec` (rejects `--http-only` or dead daemon with `remote_scheduler_not_running`), (2) repo canonical key match, (3) destination `generator` / `verifier` readiness & cross-vendor separation, (4) `kapi` version compatibility.

## 5. Security & Budget Boundaries
- `~/.kapi/nodes.toml` stores only `token_env` names (rejects inline bearer tokens/secrets).
- Remote execution defaults to `remote_runtime="local"` (immune to GUI/Orca desktop logout on Mac Mini) and `budget_policy="observe"` (track-only, never blocking coding-plan subscriptions), while supporting `--remote-runtime orca` and `--budget-policy soft|hard` opt-in.
- `daemon.py` and `router.py` net additions stay strictly `<= 80` lines each.
