# 安装 Kapi 1.0.1

Kapi 包含命令行工具 `kapi` 和可选的宿主插件。所有宿主共用同一个 CLI。

## 首次安装

准备 Git、uv 和 Python 3.11 或更高版本。支持单行直接安装：

```sh
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version
kapi doctor
```

或从本地克隆安装：

```sh
git clone https://github.com/cmzz/kapi.git
cd kapi
uv tool install --from . kapi
```

本发行版应显示 `kapi 1.0.1`。开发环境可在仓库内使用 `uv sync --locked` 和 `uv run kapi --version`，无需覆盖当前用户的工具。

若命令不可见，用 `uv tool dir --bin` 查看可执行目录，运行 `uv tool update-shell` 后重新打开终端。

## 安装所用宿主

以下命令从同一版本的仓库根目录执行。重启宿主后，在技能或命令清单中确认 `kapi-goal` 可见。

### Claude Code

```sh
claude plugin marketplace add "$(pwd)"
claude plugin install kapi@kapi --scope user
claude plugin list
```

通过 `/kapi-goal`、`/kapi-run`、`/kapi-spec`、`/kapi-analyze` 操作。已安装插件时使用 `claude plugin update kapi@kapi`。

### Codex

```sh
codex plugin marketplace add "$(pwd)"
codex plugin add kapi@kapi
codex --add-dir "$HOME/.kapi/worktrees" --add-dir "$HOME/task_log"
```

在会话中使用 `$kapi:kapi-goal`。

### Antigravity

```sh
bundle=$(mktemp -d)
python3 scripts/build_goal_plugin.py --out "$bundle"
agy plugin validate "$bundle" --strict --json
agy plugin install "$bundle"
```

### Kimi Code

在宿主中用 `/plugins` 管理本地插件，选择仓库里的 `plugins/kapi`，并授予 `$HOME/.kapi/worktrees` 与 `$HOME/task_log` 访问权限。

### Orca 多 Harness 运行时

确保 `orca` CLI 已安装并在 `PATH` 中，创建目标时传入 `--host orca --runtime orca --budget-policy soft`，跨会话续接使用 `kapi goal attach --host orca`。

## 安装后检查

```sh
kapi router list
kapi goal create --help
kapi learn status --repo .
kapi collaboration capabilities --worker local-probe
```

## 更新、迁移与卸载

- **升级**：先停运行中的守护进程并备份 SQLite 目标库，再运行 `uv tool install --force git+https://github.com/cmzz/kapi.git` 并同步更新宿主插件。
- **旧版迁移**：运行 `kapi migrate-legacy` 预览，确认后执行 `kapi migrate-legacy --apply`。
- **卸载**：停止守护进程后执行 `uv tool uninstall kapi`，并在各宿主中移除插件。
