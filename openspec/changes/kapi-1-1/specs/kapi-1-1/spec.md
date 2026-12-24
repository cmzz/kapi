## ADDED Requirements

### Requirement: Deterministic spec review anchor and noise filtering
The system SHALL deterministically classify `kapi-spec` review findings into anchored blockers, non-blocking `noise`, and unanchored critical escalations without silently discarding genuine critical risks.

#### Scenario: Filter unanchored or stylistic high findings without blocking convergence
- **WHEN** `parse_spec_review` processes review JSON containing `high` findings with `file = "-"` and no concrete file/line/requirement anchor or marked `defect_type = "style-noise"`
- **THEN** the system MUST classify those findings as `noise`, exclude them from `blocking_findings`, and report `blocking_count == 0` with `filtered_noise_count > 0`

#### Scenario: Preserve unanchored critical findings for escalation
- **WHEN** `parse_spec_review` processes a `critical` finding lacking a resolvable file/line anchor
- **THEN** the system MUST NOT silently discard it as ignored noise and MUST surface it in `escalation_findings` for targeted re-verification or user decision

### Requirement: Multi-repo read-only spec cross-review
The system SHALL support read-only mounting of related repositories via `--extra-repo` (or parent `.kapi/workspace.toml`) during `kapi-spec` review, interrogation, and writing while enforcing strict immutability on every mounted extra repository.

#### Scenario: Detect cross-repo contract break while keeping extra repos immutable
- **WHEN** `kapi spec review` runs with `--extra-repo <peer_repo>`
- **THEN** the engine MUST mount `<peer_repo>` read-only, accept `cross-repo-contract` findings anchored to `<peer_repo>`, and fail closed if `<peer_repo>`'s `git status` or `HEAD` changes during execution

### Requirement: Single-command OpenSpec-to-Goal launch with honest command-gate verification
The system SHALL provide `kapi goal from-spec` to compile a frozen OpenSpec change and `tasks.md` DAG into a runnable durable Goal using native test commands or declarative `.kapi/verify.toml` recipes without fabricating per-scenario v2 receipts.

#### Scenario: Launch a durable Goal from OpenSpec without a handwritten v2 Oracle
- **WHEN** a user runs `kapi goal from-spec --change <id> --test-cmd "<cmd>" --yes` on a Git repo with valid OpenSpec files
- **THEN** the system MUST parse `tasks.md` into deterministic idempotent tasks, bind `coverage_mode = "command_gate"`, run preflight checks, and create and start the Goal in one command while never fabricating fake per-scenario v2 checks

### Requirement: Declarative tamper-proof verification recipes with Fail-Closed preflight
The system SHALL support declarative `.kapi/verify.toml` checks executed with `argv` arrays (`shell=False` default), automatic SHA-256 protection of the recipe file and referenced scripts, and Fail-Closed `infra_blocked` status when required prerequisites are absent.

#### Scenario: Reject tampered verify config and block missing required infrastructure
- **WHEN** a worker modifies `.kapi/verify.toml` or a referenced verification script, OR a `required = true` check declares a missing `requires_bin`
- **THEN** the system MUST reject tampering as `oracle_tampering` and MUST report `infra_blocked` (never `passed = true`) on missing required infrastructure

### Requirement: Read-only sandboxed cross-vendor verification
The system SHALL support read-only sandboxed cross-vendor review over clean detached candidate commit checkouts (single-repo or multi-repo) with pre/post Git immutability guards and strict Transport ⊥ Vendor enforcement.

#### Scenario: Review full candidate checkout read-only across vendors
- **WHEN** `readonly_review` verifies a candidate commit (or multi-repo candidate set) using a cross-vendor strong verifier
- **THEN** the reviewer MUST execute against clean detached checkout(s), reject same-vendor or cheap/MiMo verifiers, fail closed if any mounted checkout is modified, and emit a structured anchored JSON verdict

### Requirement: Multi-repo Workspace Coordinator over non-Git aggregator directories
The system SHALL support a Workspace Coordinator (`.kapi/workspace.toml`) over independent per-repo v3 Goals so non-Git aggregator directories work cleanly with `kapi status` and `kapi workspace` commands, gating composite acceptance on cross-repo read-only verification.

#### Scenario: Catch cross-repo contract break in a non-Git two-repo workspace
- **WHEN** a non-Git parent directory contains `backend` and `frontend` Git repos declared in `.kapi/workspace.toml`, both pass single-repo tests, and `backend` introduces a breaking contract change against `frontend`
- **THEN** `kapi status` MUST succeed without `env_missing`, and workspace cross-repo verification MUST block composite acceptance with an anchored finding instead of marking the workspace `verified`
