# Kapi Host Plugin (`v2.1.0`)

One plugin bundle supporting **Claude Code**, **Codex**, **Antigravity**, and **Kimi Code** — all sharing the same `kapi` CLI and SQLite goal store.

## Entry Points

| Command / Skill | Purpose |
| --- | --- |
| `/kapi-goal` (`$kapi:kapi-goal`) | **Durable Meta-Harness delivery** (`Commit → Plan → Dispatch → Settle → Verify → Deliver`), Host-Native Subagent/Swarm driver (`kapi task`), Orca multi-harness parallelism, multi-repo `kapi workspace`, and Federated Human Decision Hub (`kapi hub` / `kapi inbox`). |
| `/kapi-spec "<goal>"` | **Specification-side review loop**: `kapi-spec-writer` drafts OpenSpec artifacts under a blind rubric → `openspec validate --strict` → deterministic gate → cross-vendor semantic review. |
| `/kapi-analyze` | Read cross-run telemetry (`~/task_log/_telemetry/`) and propose bounded harness improvements (read-only, human-gated). |

Subagent included: `kapi-spec-writer` (blind-rubric spec authoring). Code execution is delegated natively to host subagents (`kapi task`) or one of the 6 first-class native coding clients (`antigravity`, `codex`, `claude`, `orca`, `t3`, `mcode`).

## Executor & Router Configuration

Run `kapi router list` and `kapi router probe` inside your project to check the built-in executor profiles and passive capability snapshots. Configure project defaults in `.kapi/v3-router.toml` (falling back to `~/.config/kapi/v3-router.toml`):

```toml
[goal]
generator = "codex"
verifier  = "claude"
budget_policy = "observe"

[changes.export]
oracle_cmd     = "python3 judge.py"
protected_path = ["judge.py"]
write_scope    = ["src/export"]
```

- `from-spec` defaults to track-only `--budget-policy observe` so coding-plan subscriptions are never artificially stalled; use `--budget-policy soft` or `hard` when strict spend limits are desired.
- Credentials are referenced by environment variable name only.
- Cross-vendor isolation is enforced in code: the generator never reviews its own work.

## Installation

See the root [INSTALL.md](../../INSTALL.md) (or [INSTALL.zh-CN.md](../../INSTALL.zh-CN.md)) for single-command CLI installation and host plugin registration across Claude Code, Codex, Antigravity, Kimi Code, and Orca.

## Related Documentation

- [Architecture & Dual-Loop Overview](../../docs/architecture.md)
- [Durable Goal Playbook](commands/kapi-goal.md)
- [CLI Contract (`v2.0`)](../../docs/cli.md)
- [Controlled Collaboration Probes (`kapi collaboration`)](../../docs/collaboration.md)
