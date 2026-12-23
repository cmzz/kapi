# Kapi 60-Second Zero-Credential Quickstart

Run Kapi's real SQLite goal store, isolated Git worktrees, protected-path tamper detection, test-tampering gate, clean-checkout Independent Oracle, and budget ledger **with zero API keys and zero model spend**:

```bash
uv run python examples/quickstart/run_demo.py
```

## What happens

1. **Commit & Plan** — Initializes a temporary Git repo with a failing RFC 4180 CSV export task and pins `judge.py` as a protected path.
2. **Attempt 1 (Oracle Tampering)** — Simulates a worker rewriting `judge.py` to always return `passed: true`. Kapi detects `oracle_tampering` and blocks the candidate.
3. **Attempt 2 (Test Tampering)** — Simulates a worker deleting the failing test case. Kapi detects `test_tampering_detected` and blocks the candidate.
4. **Attempt 3 (Verified Delivery)** — Implements RFC 4180 CSV escaping cleanly inside `src/export.py`. The Independent Oracle passes on a clean checkout, settles the budget ledger, and promotes the verified commit.

## Inspect in Mission Control Dashboard

Pass `--keep` to retain the demo SQLite database and launch Kapi's local Mission Control UI:

```bash
uv run python examples/quickstart/run_demo.py --keep
# Then run the printed `kapi goal --db ... dashboard` command
```
