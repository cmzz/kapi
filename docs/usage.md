# Kapi v2.0 三层配置与实战上手指南

Kapi `v2.0.0` 已彻底转型为外层 **Zero-Trust Meta-Harness**（工程质量与持久交付控制面），完全放权内层编码循环给各原生客户端（Antigravity、Codex、Claude Code、Orca、T3Code、MiniMax Code）。完整安装与迁移见 [INSTALL.md](../INSTALL.md)（[中文版](../INSTALL.zh-CN.md)），持久目标手册见 [kapi-goal](../plugins/kapi/commands/kapi-goal.md)。

要发挥 Kapi 的最大价值，推荐 **CLI + 宿主 Plugin + 项目 `CLAUDE.md`/`.kapi/`** 三层配合。

---

## 层 1：安装 `kapi` CLI（机器级，所有宿主共享）

```bash
uv tool install --reinstall --from . kapi
kapi --version          # kapi 2.0.0
kapi doctor             # 检查 git / openspec / agent CLIs
kapi router probe       # 被动探测本机 6 大原生客户端能力快照
kapi bench run          # 运行双速 Meta-Harness 自检基准
```

外部依赖：`git`（必需）、`openspec`（规格校验）、至少一个编程 Agent CLI（`claude` / `codex` / `agy` / `orca` / `mcode`）。

---

## 层 2：安装宿主 Plugin（用户级，跨项目共享）

### Claude Code
```bash
claude plugin marketplace add "$(pwd)"
claude plugin install kapi@kapi --scope user
```
入口：`/kapi-goal`、`/kapi-spec`、`/kapi-analyze`（内置 `kapi-spec-writer` 子代理）。升级 CLI 后同步执行 `claude plugin update kapi@kapi`。

### Codex
```bash
codex plugin marketplace add "$(pwd)"
codex plugin add kapi@kapi
codex --add-dir "$HOME/.kapi/worktrees" --add-dir "$HOME/task_log"
```
入口：`$kapi:kapi-goal`、`$kapi:kapi-spec`、`$kapi:kapi-analyze`。Codex 作为生成者时，跨厂商独立审查由异源模型执行。

### Antigravity (AGY)
```bash
bundle=$(mktemp -d)
python3 scripts/build_goal_plugin.py --out "$bundle"
agy plugin install "$bundle"
```
会话内用 `kapi task next` / `kapi task checkout` / `kapi task submit` 驱动 AGY 原生并发子 Agent 卡片。

### Kimi Code
在 Kimi Code 会话内打开 `/plugins`，选择本地 `plugins/kapi` 目录并授权 `$HOME/.kapi/worktrees` 与 `$HOME/task_log`：
```bash
kimi --add-dir "$HOME/.kapi/worktrees" --add-dir "$HOME/task_log"
```

---

## 层 3：项目配置（`CLAUDE.md` + `.kapi/verify.toml`）

在目标仓库的 `CLAUDE.md` 中加入约定：

```markdown
## Kapi Meta-Harness

- 规格前置：复杂需求先走 `/kapi-spec`，确认 `openspec validate --strict` 与异源语义评审通过。
- 持久交付：已冻结的 OpenSpec 变更统一走 `kapi goal from-spec --change <id> --yes`。
- 会话内并行：在 AGY / Codex / Claude Code 中通过 `kapi task checkout` 签出隔离 worktree 并用原生并发子 Agent 推进，完成后走 `kapi task submit` 独立验收与串行 Merge Queue。
- 约束与审批：运行中动态补充的边界规则写进 `kapi goal constrain add`，所有人工审批在 `kapi hub` / `kapi inbox` 集中处理。
```

---

## 端到端闭环示例

```bash
# 1. 规格审查（或直接基于已有 openspec/changes/<id>）
# 在宿主内运行 /kapi-spec "为支付模块增加幂等键校验"

# 2. 预览并启动持久目标（默认 --budget-policy observe，不阻断订阅干活）
kapi goal from-spec --change add-idempotency
kapi goal from-spec --change add-idempotency --yes

# 3. 方式 A：前台交互模式（宿主原生并发子 Agent 卡片）
kapi task next --goal-id "$GOAL_ID"
kapi task checkout --goal-id "$GOAL_ID" --host agy
# ... 宿主原生子 Agent 在隔离 worktree 内完成开发 ...
kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"

# 3. 方式 B：无人值守后台异步并发守护 + 联邦人类决策中心
kapi daemon run --goal-id "$GOAL_ID" --exit-on-block
kapi hub --bind 127.0.0.1 --port 8765 --init-token --all-nodes
kapi goal digest --goal-id "$GOAL_ID" --since 0 --format markdown
```

## 确定性检查棘轮（0-Token 防回归）

把每次复盘揪出的真实缺陷沉淀为永久机械检查，无需耗费 Token 反复叮嘱：

```bash
kapi checks init
kapi checks run
```
