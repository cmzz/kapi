# Kapi Host Plugin (`v1.0.1`)

One plugin bundle supporting **Claude Code**, **Codex**, **Antigravity**, and **Kimi Code** — all sharing the same `kapi` CLI and SQLite goal store.

## Entry Points

| Command / Skill | Purpose |
| --- | --- |
| `/kapi-goal` (`$kapi:kapi-goal`) | **Durable 6-stage delivery** (`Commit → Plan → Dispatch → Verify → Settle → Deliver`), cross-host recovery, independent oracle verification, version series, and Orca multi-harness parallelism. |
| `/kapi-run <goal or changes> [--auto]` | **Classic 6-stage in-session loop** (`init → plan → implement → review → fix → archive`) with DAG layer scheduling and `kapi auto-decide`. |
| `/kapi-spec "<goal>"` | **Specification-side review loop**: `kapi-spec-writer` drafts OpenSpec artifacts under a blind rubric → `openspec validate` → deterministic gate → cross-vendor semantic review. |
| `/kapi-analyze` | Read cross-run telemetry (`~/task_log/_telemetry/`) and propose bounded harness improvements (read-only, human-gated). |

Subagents included: `kapi-coder` (code execution) and `kapi-spec-writer` (spec authoring).

## Executor & Router Configuration

Run `kapi router list` inside your project to check the 20 built-in executor profiles. Configure project defaults in `.kapi/v3-router.toml` (falling back to `~/.config/kapi/v3-router.toml`):

```toml
[goal]
generator = "codex"
verifier  = "deepseek"
daily_budget_usd = 2
total_budget_usd = 10

[changes.export]
oracle_cmd     = "python3 judge.py"
protected_path = ["judge.py"]
write_scope    = ["src/export"]
```

- Paid CLI agents (`codex`, `claude`, `opencode`, `agy`, etc., including when orchestrated via `--runtime orca`) require explicit `--budget-policy soft` authorization because CLI billing cannot enforce a provider-side ceiling in advance.
- Credentials are referenced by environment variable name only.
- Cross-vendor isolation is enforced in code: the generator never reviews its own work.

## Installation

See the root [INSTALL.md](../../INSTALL.md) (or [INSTALL.zh-CN.md](../../INSTALL.zh-CN.md)) for single-command CLI installation and host plugin registration across Claude Code, Codex, Antigravity, Kimi Code, and Orca.

## Related Documentation

- [Architecture & Dual-Loop Overview](../../docs/architecture.md)
- [Durable Goal Playbook](commands/kapi-goal.md)
- [Evidence-Gated Self-Evolution (`kapi learn`)](../../docs/learning.md)
- [Controlled Collaboration Probes (`kapi collaboration`)](../../docs/collaboration.md)
- [Version Series & Challenge](../../docs/series.md)
