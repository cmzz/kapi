# kapi

本仓库的 Meta-Harness CLI 是 **`kapi`**（`~/.local/bin/kapi`，Python + uv，v2.0.0）。

## 布局速览

- `src/kapi/` —— 确定性 Meta-Harness 控制面（Python 包名 `kapi`，入口 `kapi.cli:main`；`v2.0.0` 彻底瘦身至 `<= 60,000` LOC，核心聚焦 `v3/` 持久目标、独立 Oracle、串行 Merge Queue、6 大原生客户端接入层 `v3/providers/` 与联邦人工决策中心）
- `plugins/kapi/` —— 智能层 plugin：commands（`/kapi-goal` `/kapi-spec` `/kapi-analyze`）+ agent（`kapi-spec-writer`）+ hooks
- `docs/cli.md` —— `kapi` v2.0 完整 CLI 契约；`docs/principles.md` —— 核心不变量
- 运行轨迹落 `~/.kapi/` 与 `~/task_log/<PROJ_KEY>/`，工程内零侵入

## 测试与不变量

```bash
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false uv run pytest -q
uv run kapi checks run
uv run kapi bench run
bash scripts/check-doc-refs.sh
```

改 `src/kapi/` 任何行为，对应 `tests/test_*.py` 必须同步补测试，且不得突破 `tests/invariants/test_kapi_ratchet_invariants.py` 的永久防回归棘轮（`R-KAPI-1..4`）。

## 用 kapi，不要自己写脚本

任何涉及目标生命周期、任务签出/提交、环境探活、约束账本、决策收件箱、验收门禁与遥测的操作，**先跑 `kapi --help` 和 `kapi <cmd> --help`** 看现成子命令，不要为了做一次性检查手写临时脚本。

常用入口：

- `kapi goal` / `kapi task` / `kapi daemon` —— 持久目标、宿主原生并发子 Agent 驱动与单写者守护
- `kapi goal constrain` —— Working-State 约束账本（`<= 500` token 尾注入）
- `kapi router list` / `kapi router probe` —— 多厂商执行端与被动版本化能力探测
- `kapi hub` / `kapi inbox` / `kapi mcp` —— 联邦人工决策中心、CAS 审批收件箱与 5 工具超薄 MCP
- `kapi workspace` —— 多仓虚拟工作区协同与跨仓联验
- `kapi checks` / `kapi bench` —— 0-Token 确定性检查棘轮与双速 Meta-Harness 诊断基准
- `kapi spec` / `kapi verify` / `kapi doctor` —— OpenSpec 盲评规格环、质量门路由不变量与环境体检
- `kapi telemetry` / `kapi cost` / `kapi init` / `kapi resume` —— 跨 run 遥测、成本账本与经典运行环境

完整契约见 `docs/cli.md`。

## kapi 的边界（重要）

kapi **只做外层 Meta-Harness 工程质量控制面**：隔离 Worktree、独立干净检出 Oracle、串行 Merge Queue、异源只读复审、联邦人类决策与检查棘轮。

**不做**内层编码工具循环、**不放**具体项目的业务校验（业务校验留在各自仓库的 `.kapi/verify.toml` 或 `scripts/check-*.ts`）。内层文件编辑、搜索、上下文压缩与并行 UI 完全放权给宿主客户端（Antigravity、Codex、Claude Code、Orca、T3Code、MiniMax Code）。

## harness / 契约改动走 spec

harness 和 kapi 契约的任何改动，走 `openspec/` + 充分测试，并通过双审与 `kapi checks run` 门禁。
