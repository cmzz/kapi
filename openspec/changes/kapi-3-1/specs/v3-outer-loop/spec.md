## ADDED Requirements

### Requirement: Authoritative Oracle receipt enforcement
The outer-loop verifier MUST require an authoritative structured JSON receipt containing a boolean `passed` field before marking any candidate execution as passed.

#### Scenario: Missing receipt file on zero exit code
- **WHEN** the configured verification command exits with code `0` without writing a JSON receipt file
- **THEN** the verifier rejects the candidate with reason `missing_oracle_receipt`

#### Scenario: String boolean in receipt file
- **WHEN** the verification receipt JSON contains a non-boolean `passed` value such as `"false"` or `null`
- **THEN** the verifier rejects the candidate with an invalid-passed error

### Requirement: Lease-fenced and fault-isolated cross-vendor evidence review
The outer-loop evidence reviewer MUST fence verdict persistence by an active verification lease, require verbatim grounded excerpts for approvals, and isolate reviewer infrastructure failures from candidate code rejections.

#### Scenario: Expired review lease returns late approval
- **WHEN** an in-flight evidence review request finishes after its verification lease expired and rotated to a new lease
- **THEN** the store settles the incurred review spend idempotently without writing the stale verdict or promoting the candidate

#### Scenario: Ungrounded excerpt in approval claim
- **WHEN** the evidence reviewer returns an `approve` verdict whose upheld claim excerpt does not appear in the reviewed diff or verification receipt
- **THEN** the outer loop rejects the approval as `verifier_ungrounded_claim_excerpt`

#### Scenario: Transient reviewer transport or parse error
- **WHEN** the evidence reviewer encounters a transport exception, non-zero exit, or malformed JSON response
- **THEN** the outer loop preserves the verified candidate receipt, defers review without recording a `falsified_route` or incrementing task retry count, and retries review on a subsequent tick

### Requirement: Tiered budget policy and Kapi-controlled candidate sealing for external CLIs
The outer loop MUST separate `hard` and `soft` budget policies and MUST seal uncommitted worktree edits produced by sandboxed external CLIs into candidate commits before running verification.

#### Scenario: Metered CLI blocked under default hard budget policy
- **WHEN** a goal uses default `hard` budget policy with a metered external CLI generator that lacks strict pre-turn billing enforcement
- **THEN** goal creation and unattended dispatch reject execution until `soft` budget policy is explicitly authorized

#### Scenario: Sandboxed external CLI leaves uncommitted worktree edits
- **WHEN** an authorized external CLI worker exits `0` after modifying files in its isolated worktree without creating a Git commit
- **THEN** the outer loop seals the worktree changes into a candidate commit and evaluates it through the standard protected-path and verification pipeline
