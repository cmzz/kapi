# Kapi 1.0.0

Kapi is the new name of the project formerly known as **Agent Spine** (CLI `npc`). 1.0.0 is functionally identical to Agent Spine 5.0.0 and starts a fresh public history.

## What's in 1.0

- **Durable goals**: one OpenSpec change becomes one goal that survives closed chats, crashes, restarts and host switches.
- **Generation and verification are separate**: a goal is delivered only when an independent oracle passes on a clean checkout of the candidate commit.
- **Isolated execution**: Git worktrees, write scopes, protected paths and tamper detection.
- **Hard budgets**: reserve → dispatch → settle accounting; unknown cost is never treated as free.
- **Bring your own agent**: built-in executor profiles for Claude Code, Codex, OpenCode, Antigravity, Qwen Code, Kimi Code, T3 Code, Aider, OpenAI-compatible HTTP and more.
- **Version series and challenge**: carry commitments forward and re-verify them on every new version.
- **Remember + Improve** (opt-in, off by default): every finished task leaves structured memory; candidate skills are promoted only after A/B/C controlled trials. The benefit is not yet demonstrated.

## Renames

| Before (Agent Spine 5.0) | Kapi 1.0 |
| --- | --- |
| Python package / CLI `npc` | `kapi` |
| `<repo>/.npc/` | `<repo>/.kapi/` |
| `~/.config/npc/` | `~/.config/kapi/` |
| `NPC_*` environment variables | `KAPI_*` |
| Plugin `agent-spine` | `kapi` |
| `/spine-goal`, `/spine-run`, `/spine-spec`, `/spine-analyze` | `/kapi-goal`, `/kapi-run`, `/kapi-spec`, `/kapi-analyze` |
| Agents `spine-coder`, `spine-spec-writer` | `kapi-coder`, `kapi-spec-writer` |

## Compatibility (kept until 2.0)

- `npc` is still installed as an alias of `kapi`.
- If `.kapi/` or `~/.config/kapi/` does not exist, the legacy `.npc/` or `~/.config/npc/` is read instead.
- `NPC_*` variables are mirrored to `KAPI_*` when the new name is not set.
- Internal storage names are unchanged: the goal database, `spine/` worktree branches and `.spine/` worktree directories. Existing goals resume without migration.

## Known limitations

- Remember + Improve is conservative: candidate skills are composed from fixed templates. Free-form skill drafting is planned for 1.x (see [roadmap](roadmap.md)).
- `router.py` (usage-stream accounting) and `remember.py` are large and scheduled for slimming in 1.x.
- A mixed nested-usage billing case over-charges slightly; it fails closed (never under-charges).

Earlier Agent Spine release notes are kept in [history](history/README.md).

[Install and upgrade](../INSTALL.md) · [Roadmap](roadmap.md)
