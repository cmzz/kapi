# Installing Kapi (`v2.1.0`)

Kapi ships a single CLI (`kapi`) plus optional native host plugins. All hosts share the exact same CLI and SQLite goal store.

## Quick Install

### Option A: Let your AI Agent install Kapi

Paste this prompt into Claude Code, Codex, Antigravity, Cursor, T3Code, Kimi Code, or Orca:

```text
Install Kapi from https://github.com/cmzz/kapi (run scripts/install.sh or follow INSTALL.md), register the plugin for my current host, then run `kapi doctor` and `kapi goal env` to confirm readiness.
```

### Option B: One-line auto-installer

```bash
curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
```

Pass `--dry-run` to preview actions or `--skip-plugins` to install only the CLI.

### Option C: CLI only (`uv`)

Requires **Python 3.11+**, **Git**, and **[uv](https://docs.astral.sh/uv/)**:

```bash
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version   # kapi 2.1.0
kapi doctor      # check git, openspec, and available agent CLIs
kapi doctor --wire --hosts cursor,t3   # preview bidirectional IDE discovery wiring (add --apply / --undo)
kapi goal env    # probe current host & runtime
```

Or install from a local clone:

```bash
git clone https://github.com/cmzz/kapi.git
cd kapi
uv tool install --reinstall --from . kapi
```

> If `kapi` is not found in your `PATH`, run `uv tool update-shell` and open a new terminal.

## Install Host Plugins

Run from the root of your Kapi clone, then restart your host and verify `kapi-goal` appears in its command/skill list:

### Claude Code

```bash
claude plugin marketplace add "$(pwd)"
claude plugin install kapi@kapi --scope user
claude plugin list
```

Entry points: `/kapi-goal`, `/kapi-spec`, `/kapi-analyze`.

### Codex

```bash
codex plugin marketplace add "$(pwd)"
codex plugin add kapi@kapi
codex --add-dir "$HOME/.kapi/worktrees" --add-dir "$HOME/task_log"
```

Entry points: `$kapi:kapi-goal`, `$kapi:kapi-spec`, `$kapi:kapi-analyze`.

### Antigravity

```bash
bundle=$(mktemp -d)
python3 scripts/build_goal_plugin.py --out "$bundle"
agy plugin validate "$bundle" --strict --json
agy plugin install "$bundle"
```

### Kimi Code

Inside Kimi Code, open `/plugins`, select the local `plugins/kapi` directory, and grant write access to `$HOME/.kapi/worktrees` and `$HOME/task_log`.

### Orca Multi-Harness Runtime

Ensure the `orca` CLI is installed and available on `PATH`, then launch goals with `kapi goal from-spec --change <id> --yes` (auto-activates `--host orca --runtime orca --budget-policy observe`), and attach across sessions with `kapi goal attach --host orca`.

## Post-Install Verification

Run inside any Git repository (no API calls or spend):

```bash
kapi router list
kapi router probe
kapi bench run
kapi goal create --help
kapi collaboration capabilities --worker local-probe
```

Or run the zero-credential anti-tampering demo from the Kapi repository:

```bash
uv run python examples/quickstart/run_demo.py
```

## Upgrade & Rollback

1. Stop any active `kapi daemon` processes and back up your SQLite goal store (`~/.kapi/v3/`).
2. Upgrade the CLI: `uv tool install --reinstall git+https://github.com/cmzz/kapi.git` (or `--reinstall --from .`).
3. Update your installed host plugins so all hosts stay on the same version.
4. To migrate pre-1.0.1 storage paths (`~/.agent-spine/` or `.npc/`), run `kapi migrate-legacy` to preview and `kapi migrate-legacy --apply` to migrate.

## Uninstall

```bash
uv tool uninstall kapi
```

Then remove the plugin from your host's plugin manager.

---

中文完整安装、迁移与回退说明见 [INSTALL.zh-CN.md](INSTALL.zh-CN.md)。
