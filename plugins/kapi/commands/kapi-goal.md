---
name: kapi-goal
description: 用独立验收和持久预算创建、接管或检查同一个 OpenSpec 目标。
category: Workflow
---

# 跨宿主目标

`kapi daemon` 持有调度权。设置 HOST 为本宿主映射中的来源标识。每次目标操作都传入该来源。本入口负责把需求和授权交给它，展示实际进展。不要启动第二个调度循环、用聊天轮询或复制另一宿主的私有会话。直接从 Claude Code 命令进入时使用 `--host claude`。其他入口按自身的宿主映射填写来源。

## 0. 零摩擦快捷入口（推荐：单仓 `from-spec` 与多仓 `workspace`）

- **单仓 OpenSpec 变更**：若仓库已冻结 `openspec/changes/$CHANGE/`，直接运行 `kapi goal from-spec --host "$HOST" --change "$CHANGE"` 查看一屏预览（自动解析 `tasks.md` DAG、按 `.kapi/verify.toml` → `.kapi/config.toml` `[verify]` → 项目测试栈自动采用验收命令并 SHA-256 锁定、以诚实 `command_gate` + 只读沙盒异源审查启动，默认强模型异源 `claude` + `codex` 与**只记录不阻断预算 `observe`**，彻底避免 coding plan 订阅被单次 `$0.36` 或日/总预算上限卡死；若历史旧 Goal 处于 `paused_budget`，可直接 `kapi goal resume --goal-id "$GOAL_ID" --budget-policy observe` 一键放行）；确认后加 `--yes`（或 `--run`）一键建目标、导任务并启动。
- **严禁多余盘问与手写 Oracle**：当仓库已有 `.kapi/verify.toml`、`.kapi/config.toml` `[verify]` 或标准测试命令时，**禁止**退回旧版 `kapi goal create --verifier-cmd` 触发 `oracle_describe_failed:1` 或要求用户手写 v2 Oracle 脚本，也**禁止**就预算策略/小额预算上限反复追问用户——默认 `observe` 只记账不限流，直接以 `from-spec` 一屏预览交付确认即可（仅当用户明确要求硬/软封顶时传 `--budget-policy soft|hard`）。
- **非 Git 多仓虚拟项目**：若当前目录包含多个独立或软链 Git 仓库（如前后端分离项目），优先使用 `kapi workspace init` / `kapi workspace status` / `kapi workspace goal --change "$CHANGE" --yes` / `kapi workspace verify` / `kapi workspace digest`。每个子仓跑独立 v3 Goal，终验时同时只读挂载全部子仓的不可变候选提交做跨仓契约审查并写入 Composite Checkpoint。
- **强制路由原则**：只要已有冻结 OpenSpec 且进入多轮或过夜无人值守实施，一律进入 `kapi goal from-spec` 或 `kapi workspace goal`，禁止退回裸 subagent 手工编排。
- **启动前 Live 鉴权自检**：创建或启动前确认实际执行端 OAuth/API 可用（例如执行端若为 `claude` / `codex`，不轻信静态二进制存在）；若运行时仍遇鉴权/配额 0-token 秒挂，Kapi 会自动熔断为 `needs_human`（`worker_<auth_code>`，不烧重试次数与预留额）。
- **v1.2.0 Harness 临时沙盒与受控工具自由**：每个 Worker attempt 都会获得仓库外的临时工作区 `$KAPI_SCRATCH_DIR`（支持本机 `localhost` 回环起临时验证服务/代理，验收前自动强制销毁、绝不污染 Git 交付树）；本地 Codex Worker 可按需通过 `KAPI_CODEX_ALLOW_MCP` 放行局部工具 MCP（仅限 Worker，Verifier 保持纯净），Verifier 可通过 `KAPI_VERIFIER_EMPIRICAL=1` 启用 L2 只读实证沙盒；若合理重构既有测试（如 `@pytest.mark.parametrize`），可在提交信息声明 `Kapi-Test-Refactor: <原因>`，由异源 Verifier 进行语义裁决（不自动豁免、零信任不降级）。
- **v1.3.0 双模式执行契约（前台原生 Subagent/Swarm 可视化 × 后台常驻抗合盖，全宿主统一）**：
  - **模式 1 · 前台交互 Host-Native Subagent / Swarm 模式（Antigravity / Codex / Claude Code 会话内强烈推荐）**：不要把整个 Goal 塞进一条阻塞的 `kapi daemon run` 黑盒命令里让界面只显示 `1 background command`！改为**宿主协调者在顶层驱动原生子 Agent**：
    1. `kapi task next --goal-id "$GOAL_ID"` 查看当前 DAG 就绪可并发任务（`v1.4.0` 起 `from-spec` 默认 `max_concurrency=4`，且对未显式限定 `write_scope:` 的通配 `["."]` 任务启用**乐观 Worktree 并发** + 串行 Merge Queue 自动 Rebase，仅对显式声明重叠 `write_scope:` 的任务保底串行；若某任务未放行，`blocked_ready_tasks` 会精确返回原因，**无需绕开 Kapi**）；
    2. 对 `selectable_tasks` 中的**全部可并发任务同时**调用 `kapi task checkout --goal-id "$GOAL_ID" --task-id "$TID" --host "$HOST"` 原子预留租约、创建独立隔离 worktree 与 `$KAPI_SCRATCH_DIR`、注入只读 `.kapi-spec/` 快照并返回 `subagent_prompt`；
    3. **用当前宿主的原生并发工具**（Antigravity 的 `invoke_subagent` / `swarm`、Codex 的原生 subagent、Claude Code 的 `Agent` / Agent Teams）并行派发所有子 Agent 去各自 `worktree_path` 干活——用户 UI 上 100% 出现原生多路并发子 Agent 卡片、实时 token 与并发进度！
    4. 子 Agent 完成后，协调者运行 `kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"`——Kapi 自动销毁 scratch、校验 `.git`/`.kapi-spec/`/`write_scopes`/`protected_paths`、独立干净检出跑 Oracle + 跨厂商只读复审 + 串行 Merge Queue 晋升（若封板或验收拒绝，清理 worktree 前会自动把未晋升 diff 归档为 `archived_patch` 供重试复用；中断用 `kapi task abort`，长任务可调 `kapi task heartbeat`）。
  - **模式 2 · 后台常驻抗合盖模式（Mac Mini / VPS / 过夜无人值守）**：
    - `kapi daemon run` 默认向 stderr 输出实时进度行（不再是 `Empty log` 黑盒），并在全宿主共享认证移动控制面 `kapi serve --bind <127.0.0.1|Tailscale IP> --port 8765 --init-token`；
    - 事务 Outbox 推送与失联告警：在 `~/.kapi/notify.toml` 或环境变量配置 `ntfy` / 飞书（Lark）HMAC Webhook / 通用 Webhook 与 `KAPI_HEARTBEAT_URL`，用 `kapi notify test` / `kapi notify status` / `kapi notify drain` 验证；
    - Mac Mini 24×7 部署：用 `kapi service render --target launchd` 或 `kapi service install --label main --bind <Tailscale IP>` 生成无明文密钥的 `LaunchAgent`（另附 `--target systemd` 与 `docker-compose` 模板），配合 `DaemonLock` 防止重复 daemon 撞库；
    - 受控自举授权：仅当已安装的外部 `kapi` 进程位于目标仓库 `src/kapi` 之外时，可显式传 `--allow-kapi-source-edits` 进行受审自举。
- **v1.4.0 跨机远端提交（抗合盖：笔记本提单 → Mac Mini 24×7 自治执行 → 回拉已验交付）**：
  - 登记并探测远端常驻节点（无明文密钥 `~/.kapi/nodes.toml`，支持 `orca_paired` / `ssh` / `http`）：`kapi node add macmini-1 --transport ssh --ssh user@100.x.y.z --remote-repo /path/to/repo`（或 `--transport orca_paired --orca-env macmini` / `--transport http --control-plane-url http://100.x.y.z:8765 --token-env MACMINI_TOKEN`），再执行 `kapi node probe macmini-1` 校验远端调度心跳、仓库规范身份与跨厂商配置；
  - 一键提交到远端并合盖离线：`kapi goal from-spec --change "$CHANGE" --node macmini-1`（预览）→ 追加 `--yes` 自动校验本地工作区干净、同步精确 `base_sha`（共享 `origin` 传输 ref 或临时 `git bundle`）、幂等落盘到远端单写者 SQLite，并在本地记录只读回执（`kapi goal remote-list` 查看，绝不双写分脑）；
  - 远端状态与交付回拉：`kapi goal status --node macmini-1 --goal-id "$GOAL_ID"` 查询远端权威进度；远端独立验收通过后执行 `kapi goal fetch --node macmini-1 --goal-id "$GOAL_ID"` 按精确 SHA 校验拉回 `refs/kapi-remote/macmini-1/$GOAL_ID`。
- **v1.5.0 联邦决策中心、真并发本地调度与超薄 MCP**：
  - **联邦决策中心（`kapi hub` / `kapi inbox`）**：运行 `kapi hub --bind 127.0.0.1 --port 8765 --init-token [--all-nodes]` 启动零外依赖决策中心 Web UI，或用 `kapi inbox [--all-nodes] [--json]` 统一查看所有本地仓与在线远端节点的 `NEEDS YOU`（含预算缺口、`facts_digest`、非审批阻塞与 `awaiting_coordinator`）及 `DELIVERED` 交付物；人类审批通过 Hub UI 或 `kapi inbox decide --goal-id "$GOAL_ID" --decision approved|rejected --revision "$REV" --idempotency-key "$KEY"` 路由回权威单写者 SQLite（离线远端节点 Fail-Closed 拒绝写入）。
  - **超薄 Stdio MCP（`kapi mcp`）**：纯 stdlib JSON-RPC 2.0 MCP 服务，严格只暴露 5 个只读/提议工具（`kapi_inbox_list`、`kapi_decision_inspect`、`kapi_goal_status`、`kapi_task_next`、`kapi_task_submit`），**零静默审批权限**。
  - **极速本地真并发与低摩擦验收**：`kapi goal from-spec` 默认 `verifier_review="final"`（中间任务通过确定性 Oracle 后即刻晋升，终验 `final` 阶段执行一次完整跨厂商只读 LLM 复审；仍可用 `--verifier-review milestone|always|off` 覆盖）；`kapi daemon run` 与 `kapi serve` 默认启用本地 4 路异步并发调度器（`--max-goal-workers 4`，可加 `--sync` 回退串行）与独立 Outbox 选择性打扰推送。
  - **热路径自演化解耦**：调度热路径默认关闭 `remember`/`learning`/`experience` 钩子以消除延迟抖动，需启用自演化实验时显式设置环境变量 `KAPI_ENABLE_SELF_EVOLUTION=1`。

## 1. 先识别请求

- 已有目标先执行 `kapi goal show --host "$HOST" --goal-id "$GOAL_ID"` 和 `kapi goal digest --host "$HOST" --goal-id "$GOAL_ID" --format markdown`。只读请求到此结束。使用原仓库、目标库和原授权。换宿主不会改动 worker。
- 新目标检查 `kapi --version`、`kapi goal create --help` 和 `kapi router list`。在目标仓库读取已有项目配置，预填可推导的变更、验收命令、允许写入范围、金额和执行端。只询问确实缺失的决策。无法确认的必验项、无法执行的判据和未知上游均应列明，不得自动换工具或退回未绑定方式。
- 复用原请求标识。没有原请求时生成一次新标识，记录到交接信息。不要把密钥、私有对话或隐藏样本放进目标。

## 2. 预览及授权

选择一个 OpenSpec 变更。先用预览检查起始提交、场景清单、排除项、独立验收、范围、执行与复审上游、总预算和单日上限。例如在已填好变量的 Bash 环境使用以下参数。

```bash
args=(--host "$HOST" --change "$CHANGE" --request-id "$REQUEST_ID"
  --title "$TITLE" --objective "$OBJECTIVE" --write-scope "$SCOPE"
  --verifier-cmd "$ORACLE" --protected-path "$CHECK_FILE"
  --generator "$WORKER" --verifier "$REVIEWER" --budget-policy "$POLICY"
  --total-budget-usd "$TOTAL" --daily-budget-usd "$DAILY")
kapi goal create "${args[@]}" --preview
```

- 只读时省略写入范围，多个范围分别传入。需要时加 `--target-metric`、`--metric-direction`、`--planner`、`--holdout-dir`、`--verifier-review` 等可选项。使用独立项目验收命令和结构化回执。启用模型复审须有异源、无工具能力。计划建议不构成通过证明。
- 只采用用户授权的预算。`hard` 为默认策略，付费且不能强制硬上限的工具需明确授权 `soft`。软策略会预留并在确认超支后停止，不能确保供应商账单事前封顶。无法计量时保留预留额。
- 用户确认后，以相同参数和预览返回的摘要执行 `kapi goal create "${args[@]}" --expect-digest "$DIGEST"` 并记录目标标识。如摘要已变，重新展示差异。用户选择现有未绑定兼容目标时，保持其原有口径，不能追认逐项通过。

### 2.1 继续同一产品目标的下一项变更

- 用户要追加或调整承诺时，先从原目标运行 `kapi goal series --host "$HOST" --goal-id "$GOAL_ID"`，查看 `latest` 和累计费用。沿用原仓库与库。先核对已部署版本的 `goal create --help` 中有 `--continue-from`。首个成功接续会升级整个库到 40，先停旧进程、对账和备份。仅查看无需升级。
- 用最新的已验或已暂停且结清的版本运行 `kapi goal create --host "$HOST" --change "$NEXT" --continue-from "$LATEST" --preview`。展示父提交、有效承诺、退出和改义、非目标、写入范围与剩余额度。判据不兼容时停下说明缺口。不得以 `--parent-goal` 或新建独立目标代替接续。
- 用户同意后用相同参数把 `--preview` 换成 `--expect-digest "$DIGEST" --request-id "$REQUEST_ID"`。仅当 `preview.series.requires_acceptance` 为真且用户明确同意替换时追加 `--accept-replacements`。后续以返回的新目标 ID 登记和启动。
- 预测和旧证据仅供参照。终验检查新版完整场景。汇报当前系列时只引用 `series` 顶层 `delivery_sha`，其为空时展示最新版缺口。旧版的通过记录不能用于新版结案。

## 3. 登记和启动

4.2 首次规划可读取本项目已通过独立验证的建议。仅在实际规划者可确认与目标登记的执行配置完全一致时，调用 `kapi learn plan --repo "$REPO" --goal-id "$GOAL_ID" --profile "$PLANNER"` 并沿用该目标库。只在返回 `offered` 时将正文作为本次规划的参考。未启用、旧版、不匹配或无法核实均沿用原流程。材料不得扩大授权、改变验收口径或传给裁判。不要将正文复制进子任务描述。

用稳定的步骤键逐项执行 `kapi goal add-task --host "$HOST" --goal-id "$GOAL_ID" --task-key "$KEY" --subject "$SUBJECT" --description "$DESC"`。按需追加可重复的 `--scenario`、`--depends-on`、`--write-scope` 或显式 `--optional`。中断后以原键重放，不能随机换键。当前版本可能已经满足要求，允许空计划验现状。

```bash
kapi goal show --host "$HOST" --goal-id "$GOAL_ID"
kapi goal start --host "$HOST" --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
```

核对初始计划完整性后使用 show 返回的计划摘要和原启动键。优先交给已有 daemon，否则由授权的运行环境托管 `kapi daemon run --goal-id "$GOAL_ID" --exit-on-block`（单目标遇 `needs_human`/`paused` 且无 `wake_at` 时立刻返回退出码 `3` 与结构化阻塞摘要，避免上层协调者空等超时）。仅试跑一次时使用 `--once`。外部进程中断后重新启动会从持久记录恢复。

## 4. 交接和停止条件

`kapi goal digest --host "$HOST" --goal-id "$GOAL_ID" --format json` 提供可复查记录。回报当前提交、已验收版本（区分当前提交 `passed` 与阶段累计 `cumulative_passed`）、必验缺口、实付与预留、下次唤醒或待决事项。若单个任务因契约歧义或细节留白失败导致目标进入 `needs_human`/`paused`，无需重建整条 Goal——可直接用 `kapi goal amend-task --host "$HOST" --goal-id "$GOAL_ID" --task-id "$TASK_ID" --revision "$REVISION" --append-note "$NOTE" --retry` 补充任务说明并重置重试计数（不触碰契约、受保护路径、Oracle 命令、写范围或场景集），再用新版本恢复运行。审批前先核对当前待批项，明确授权后才调用 `kapi goal approve`、`kapi goal pause`、`kapi goal resume` 或 `kapi goal set-worker` 对应操作。暂停、恢复或审批均附上 `--host "$HOST" --revision "$REVISION"`，审批还需同一待批项的 `--approval-id` 和明确决定。若版本变化，先重读。更换执行端先执行 `kapi goal set-worker --host "$HOST" --goal-id "$GOAL_ID" --revision "$REVISION" --worker "$WORKER" --preview`，核对上游和费用后将预览参数替换为 `--expect-digest "$DIGEST"`。已有权限不足时停止并说明。日限等待、正常复审补证和对账由 daemon 接续。ZCode 仅按显式交接处理。禁止将未运行的复审、模拟试验或人工交接标为自动完成。终验通过交回证据，不自动发布、合并或归档。
