## ADDED Requirements

### Requirement: Transport and vendor identity separation
The system SHALL treat Orca strictly as an execution runtime transport and caller host, and SHALL bind every attempt to the underlying generator profile's canonical vendor and fingerprint rather than an opaque Orca identity.

#### Scenario: Reject same-vendor generator and verifier under Orca runtime
- **GIVEN** a goal configured with Orca execution runtime and verifier profile `codex`
- **WHEN** a user creates the goal or adds a task targeting generator profile `codex` (or any profile resolving to vendor `openai`)
- **THEN** the system MUST reject the configuration before reserving budget or dispatching any worker

#### Scenario: Reject hard budget policy for Orca coding execution
- **GIVEN** a goal configured with Orca execution runtime and `budget_policy = "hard"`
- **WHEN** the goal is created or scheduled for a coding task
- **THEN** the system MUST refuse dispatch and require explicit authorization with `budget_policy = "soft"`

### Requirement: Kapi-owned isolated worktree and tamper-proof sealing
The system SHALL retain exclusive authority over creating, snapshotting, verifying, sealing, and cleaning up candidate Git worktrees, and SHALL launch Orca workers against the exact Kapi-created workspace without trusting worker self-reports.

#### Scenario: Reject worktree gitdir tampering or out-of-scope edits
- **GIVEN** a running Orca attempt bound to a Kapi-created isolated worktree and task `write_scopes`
- **WHEN** the worker reports completion after modifying a file outside `write_scopes`, altering a protected path, or tampering with `.git`
- **THEN** the system MUST fail the attempt, refuse to promote any commit to `goal_branch`, and preserve the failure reason in the durable ledger

#### Scenario: Reject promotion when independent verification fails
- **GIVEN** an Orca worker that reports `worker_done` with `succeeded` on a candidate commit
- **WHEN** the independent Oracle command exits non-zero or fails contract validation on a clean detached checkout of that candidate commit
- **THEN** the system MUST reject the candidate, keep `goal_branch` at its previous verified checkpoint, and keep the worker workspace inspectable

### Requirement: Crash-recoverable idempotent dispatch and fail-closed stopping
The system SHALL persist mutation intent with a deterministic request identifier outside the candidate worktree before invoking Orca worker creation, reconcile ambiguous mutations via request lookup and run inspection on restart, and quarantine any workspace whose stop outcome is unconfirmed.

#### Scenario: Recover across all four crash fault points without duplicate launches or double billing
- **GIVEN** an active Orca goal where the coordinator process crashes before CLI invocation, mid-dispatch after request submission, while the worker is running, or prior to candidate sealing
- **WHEN** reconciliation runs on restart
- **THEN** the system MUST launch at most one Orca worker per attempt, charge at most one reservation per attempt, and recover an already-accepted dispatch via its recorded request identifier without duplicating work

#### Scenario: Quarantine workspace on stop_unknown or worker-abandon
- **GIVEN** a running Orca dispatch that times out, is cancelled, or is explicitly abandoned
- **WHEN** Orca reports `stop_unknown` or `worker-abandon` completes without proof of process exit
- **THEN** the system MUST record `fenced_unknown` status, lock the worktree against reuse or automatic deletion, retain the conservative budget reservation, and pause the goal for human reconciliation

### Requirement: Session-bound coordinator attachment and takeover
The system SHALL bind an Orca goal to the caller's live Orca coordinator handle and pause safely without losing ledger state when the coordinator terminal disconnects.

#### Scenario: Rebind disconnected coordinator via attach
- **GIVEN** an Orca goal whose coordinator terminal handle becomes invalid (`no_active_sender_terminal`)
- **WHEN** the daemon tick detects the disconnection and the user subsequently runs attach from a new live Orca terminal
- **THEN** the system MUST pause the goal in `awaiting_coordinator` without failing in-flight work, rebind the Orca Run via `run-use`, and resume coordination on the same ledger and checkpoints

### Requirement: Per-task heterogeneous routing and disjoint-scope parallel merge queue
The system SHALL support per-task generator profile overrides, bounded concurrent execution of coding tasks whose normalized `write_scopes` are strictly pairwise disjoint, and a serial rebase-and-reverify merge queue into `goal_branch`.

#### Scenario: Run two heterogeneous harnesses concurrently on disjoint write scopes
- **GIVEN** an active Orca goal with `max_concurrency >= 2`, Task A scoped to `frontend/` using profile `claude`, Task B scoped to `backend/` using profile `codex`, and Task C depending on both A and B
- **WHEN** scheduling runs while both A and B are ready
- **THEN** the system MUST dispatch A and B concurrently while keeping C blocked until both A and B reach `verified`

#### Scenario: Block concurrent dispatch when write scopes overlap
- **GIVEN** an active Orca goal with `max_concurrency >= 2` and two ready tasks whose normalized `write_scopes` overlap (or where either scope is empty)
- **WHEN** scheduling runs
- **THEN** the system MUST dispatch only one of the overlapping tasks and keep the other pending until the first settles

#### Scenario: Evict conflicting or regressing parallel candidate without corrupting goal_branch
- **GIVEN** two parallel tasks A and B branched from the same base commit where A promotes first and B either hits a Git rebase conflict or fails independent Oracle verification after clean rebase onto A
- **WHEN** B enters the serial merge queue
- **THEN** the system MUST abort/discard the temporary rebase, evict B with a structured conflict or regression reason, and leave `goal_branch` unchanged at A's verified commit

### Requirement: Structured message bridge and approval gate mirror
The system SHALL exchange only structured contract, commit SHA, evidence path, and blocker metadata via Orca messaging and SHALL mirror Kapi human approvals into Orca decision gates without letting Orca gates bypass Kapi revision-checked authorization.

#### Scenario: Mirror pending approval to Orca gate and resolve only after Kapi commit
- **GIVEN** a goal with a pending Kapi human approval
- **WHEN** gate synchronization runs and a human subsequently approves or rejects via Kapi with matching `--revision`
- **THEN** the system MUST create a corresponding Orca decision gate with structured options and resolve that Orca gate only after Kapi commits the approval decision

### Requirement: Host environment detection and effectiveness-first Orca auto-activation
The system SHALL provide a read-only environment probe (`kapi goal env` and `--preview` `environment` output) without leaking raw environment variable values, and SHALL automatically activate `execution_runtime = "orca"` (with `budget_policy = "soft"`, `max_concurrency = 2`, and strong cross-vendor defaults) when running inside an active Orca terminal with the Orca CLI available unless overridden with `--runtime local`.

#### Scenario: Auto-activate Orca multi-harness runtime inside an active Orca terminal
- **GIVEN** a process running inside an Orca terminal with `ORCA_TERMINAL_HANDLE` set and `orca` on PATH
- **WHEN** the user runs `kapi goal env` or creates a goal without passing `--runtime local` or `--budget-policy hard`
- **THEN** the system MUST report `detected_host = "orca"`, `recommended_runtime = "orca"`, `automatic_runtime_switch = true`, omit raw environment values from output, preserve caller-independent `contract_digest` for identical resolved policy, and automatically activate `execution_runtime = "orca"`, `budget_policy = "soft"`, `max_concurrency = 2`, and strong cross-vendor defaults (while still rejecting explicit `--budget-policy hard` on Orca)
