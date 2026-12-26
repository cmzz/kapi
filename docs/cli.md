# Kapi CLI 契约（v2.0）

本文件定义 Kapi `v2.0.0` 外层 Meta-Harness CLI 的稳定对外接口。所有命令默认遵循以下约定：

- **stdout**：确定性单行 JSON 对象（`--format markdown` 或 `--version` 除外）
- **stderr**：人类可读诊断、告警与错误详情
- **exit code**：`0` 成功 · `1` 业务/门禁失败 · `2` 参数用法错误 · `3` 环境缺失 · `4` 外部依赖缺失

> **v2.0.0 瘦身说明**：Kapi 2.0 永久移除了早期单终端流水线、内置 HTTP 编码工具循环、版本接续 `series` 与实验性 A/B/C 自进化模块（净瘦身 `-41.1%`），聚焦于 `v3` 持久目标控制面、6 大原生客户端接入、联邦人工决策中心与确定性检查棘轮。

---

## 1. 持久目标与控制面（`kapi goal` / `kapi daemon` / `kapi task`）

| 命令 | 职责 |
| --- | --- |
| `kapi goal env` | 只读探测当前宿主（Orca / AGY / Claude / Codex / Kimi / CLI）与推荐运行时 |
| `kapi goal from-spec --change <id> [--yes]` | 一键编译 OpenSpec `tasks.md` DAG、SHA-256 锁定 `.kapi/verify.toml` 并发起目标（默认 `--budget-policy observe`） |
| `kapi goal create` / `add-task` / `start` | 底层显式协议：预览摘要锁定、注册 DAG 任务并原子启动 |
| `kapi goal show` / `list` / `digest` | 查看目标详情、列表与增量进展摘要（支持 `--since <cursor>` 与 `prefix_hash`） |
| `kapi goal constrain add\|close\|list` | 管理 `<= 500` token 的 Working-State 约束账本（尾注入至后续 Worker Prompt，保住 KV Prefix Cache） |
| `kapi goal amend-task` / `resume` / `attach` / `dashboard` | `needs_human` 任务纠偏、状态恢复、Orca 断线接管与本地 Mission Control |
| `kapi daemon run [--goal-id G] [--exit-on-block]` | 崩溃自愈单写者守护进程（默认有界异步并行调度、单任务局部阻断、Warm Retry 与隐式 Git Checkpoint） |
| `kapi task next\|checkout\|heartbeat\|submit\|abort` | Host-Native Subagent / Swarm 控制反转原语：签出隔离 worktree 与 `$KAPI_SCRATCH_DIR`，完成后走独立 Oracle 与串行 Merge Queue |

---

## 2. 6 大原生客户端路由与能力探测（`kapi router` / `kapi bench`）

| 命令 | 职责 |
| --- | --- |
| `kapi router list` | 列出所有内置执行端（含 `agy`、`codex`、`claude`、`opencode`、`mcode`、`t3code`、`deepseek`、`ollama` 等）及跨厂商隔离属性 |
| `kapi router probe [--provider <name>]` | 被动探活与版本化 `ProviderSnapshot` 采集（检测 CLI 版本、ACP / App-Server 协议能力与配额/鉴权可用性） |
| `kapi bench run` | 运行双速 Meta-Harness 诊断基准切片（CLI 启动延迟、DAG 调度、Clean-Checkout Oracle、Constraints Ledger 与防回归检查，输出单行纯 JSON） |

---

## 3. 独立验收、检查棘轮与预算账本（`kapi oracle` / `kapi checks` / `kapi ledger` / `kapi registry`）

| 命令 | 职责 |
| --- | --- |
| `kapi oracle`（支持 `verifier` 别名） | 独立防篡改验收裁判协议与干净检出复验 |
| `kapi checks init\|prove\|promote\|run\|retire\|audit` | 0-Token 确定性项目检查棘轮（隔离 worktree Red-Before-Green 机械证伪 + WAL 原子晋升进 `.kapi/verify.toml`） |
| `kapi ledger` | SQLite 美元/Token 消耗账本查询与核账（`observe` / `soft` / `hard` 三档策略） |
| `kapi registry` | 跨运行合格验收工具注册表（HarnessGym） |

---

## 4. 联邦人工决策中心、多仓与跨节点（`kapi hub` / `kapi inbox` / `kapi mcp` / `kapi workspace` / `kapi node` / `kapi serve`）

| 命令 | 职责 |
| --- | --- |
| `kapi hub` | 联邦人工决策中心 Web 控制台（支持 Shared DAG Workbench 与 CAS 写回真源） |
| `kapi inbox` | 聚合本地与远端待办审批/交付列表并执行 Owner-Routed CAS 裁决 |
| `kapi mcp` | 零依赖纯 stdlib JSON-RPC 2.0 Stdio MCP 服务（严格 5 个只读/提议工具，0 静默审批，返回 `<= 12k` 字符截断） |
| `kapi workspace` | 多仓虚拟项目协同（跨多仓库并行 Goal + 只读跨仓契约联验） |
| `kapi node` / `kapi remote` | 跨节点无明文密钥远端目标派发（`orca_paired` / `ssh` / `http`）与精确 SHA 验签回拉 |
| `kapi serve` / `kapi service` / `kapi notify` | 零依赖常驻移动控制面、`launchd`/`systemd` 服务管理与事务 Outbox 推送（`ntfy` / 飞书 / HMAC Webhook） |

---

## 5. OpenSpec 规格环、体检与经典辅助命令

| 命令 | 职责 |
| --- | --- |
| `kapi spec interrogate\|write\|fix\|review\|analyze` | 盲评规格环：模式盘问 → `kapi-spec-writer` 起草 → `openspec validate --strict` → 确定性门禁 → 跨厂商语义评审 |
| `kapi spec-report` | 单变更确定性收尾表现回执 |
| `kapi verify` | 质量门复跑测试（`kapi verify tests`）与跨厂商路由不变量检查（`kapi verify routing`） |
| `kapi doctor` | 环境前置体检（`git`、`openspec`、Agent CLIs 与配置完备度） |
| `kapi init` / `kapi resume` / `kapi state` / `kapi git` / `kapi clean` | 经典运行上下文管理、工作树健康与目录清理 |
| `kapi telemetry` / `kapi cost` | 跨 run 派生遥测聚合（`~/task_log/_telemetry/`）与按后端成本拆分 |
| `kapi collaboration` | 受控只读多 Agent 协作对照探针（`solo` / `relay` / `swarm`） |
| `kapi migrate-legacy` | 将 1.0.1 之前的旧目录迁移至 `~/.kapi/`（默认 dry-run，`--apply` 执行） |
