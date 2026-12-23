## ADDED Requirements

### Requirement: Recheck a frozen delivery independently
Kapi MUST compare one verified delivery with its descendant using the same independently supplied checks. New observations MUST remain separate from the original verdict.

#### Scenario: A new regression test exposes an old failure
- **WHEN** a confirmed suite reports a negative check for the original and a positive check for the candidate
- **THEN** report a fix with both commit IDs and evidence digests, and leave the original final receipt and budget unchanged

#### Scenario: The inputs have changed
- **WHEN** the suite, goal or candidate changes after preview
- **THEN** refuse execution under the previous digest

#### Scenario: The judge is inconclusive
- **WHEN** either checkout has missing, malformed or contradictory evidence
- **THEN** fail the comparison without classifying a fix

#### Scenario: A candidate has a regression
- **WHEN** the original passes a check and the candidate fails it
- **THEN** retain the comparison on the requested version, identify the regression and return a nonzero status

#### Scenario: The target is not an authorized historical delivery
- **WHEN** the original has no valid delivery or the candidate has unrelated history or changed protected files
- **THEN** refuse the recheck before executing the supplied suite

### Requirement: Repeat a comparison before reporting fixes
A recheck MUST bind its repetition count at preview and require consistent per-scenario verdicts on both sides. Only verdict changes indicate instability. Evidence text may vary.

#### Scenario: Repeated comparisons agree
- **WHEN** the same confirmed pair of commits is tested for two to five rounds
- **THEN** use a fresh checkout per side and round, store the per-round evidence digests, and publish one comparison only when all verdicts agree

#### Scenario: A verdict fluctuates
- **WHEN** either side changes its verdict for any scenario
- **THEN** report which side and which scenarios were unstable, return a nonzero status with comparable false, and do not classify or append fixes

#### Scenario: Partial or modified runs
- **WHEN** the requested repetition count changes after preview or a judge fails during a later round
- **THEN** reject the comparison without publishing any partial observations

#### Scenario: Single round compatibility
- **WHEN** the repetition count is one or omitted
- **THEN** preserve the prior single-round approval digest and behavior
