## ADDED Requirements

### Requirement: Durable office execution

The runtime MUST expose recoverable work truthfully across process loss without dispatching duplicate work.

#### Scenario: Live lease
- **WHEN** an office job has a live lease at process restart
- **THEN** reconciliation leaves its single attempt in place.

#### Scenario: Expired visibility
- **WHEN** the last worker process disappeared and its lease has expired
- **THEN** the digest exposes the lease expiry and a stale or expired health signal without lease tokens, before any new worker starts.

#### Scenario: Reclaim once
- **WHEN** two startup reconciliations see the same expired lease without a candidate
- **THEN** they close the attempt once and make one task ready, with no cost or dispatch.

#### Scenario: Stale writer
- **WHEN** the old worker tries to renew its reclaimed lease with fresh progress
- **THEN** the old token cannot change state.

#### Scenario: Daemon error
- **WHEN** a bounded daemon run cannot load a specified goal
- **THEN** the top-level result reports failure and the process exits nonzero.
