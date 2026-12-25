# Kapi 产品路线

目标是让一项工程需求跨会话、跨宿主和跨版本持续交付。接手者应能查到当前版本、已通过的要求、剩余缺口、已花费用和下一步行动。

| 能力 | 当前设计 | 验证重点 |
| --- | --- | --- |
| 持久目标 | [单一调度者](../openspec/changes/kapi-3-0/proposal.md)与[独立验收](../openspec/changes/kapi-3-1/proposal.md) | 重启、过期结果、费用核对与候选提交身份 |
| 跨宿主接管 | [执行端与宿主分离](../openspec/changes/kapi-3-2/README.md) | 切换时保持目标、提交、授权及账本连续 |
| 跨变更接续 | [版本历史与复测](series.md) | 在新版本上重新验证全部有效要求，保留原始验收依据 |
| 项目学习与协作 | [4.2 的选择](history/kapi-4-2.md) | 验证新任务是否受益，区分实际行为与请求的协作方式 |

## 后续验证

- 选取相互独立的项目和未用于提炼方法的任务。预先固定质量、成本、干预次数和交付后回退的统计方式。
- 对长任务验证关闭会话、进程重启、跨日余额变化和工作树恢复。分别核对未完成调用、已确认副作用和重复派发。
- 逐个评估协作宿主的成员身份、通信、完整计费与全员停止。执行端缺少证据时继续使用常规路径。

当前支持范围见[发布说明](release-1.0.1.md)。

## 1.0 · 自我迭代（已发布，即 1.0 之前的 5.0）

从通过独立核验的项目经验生成成对的 Skill 和检查工具。[预览](history/kapi-5-preview.md)实现离线合成与诊断。[设计与晋级路径](../openspec/changes/kapi-5-0/design.md)覆盖独立对照、隔离运行、有限采用和自动回退。未经独立试验，候选不进入正式调度。

当前定位：证据门控的项目私有经验学习，机制达到「验证后晋级」一层。

- 自动：任务终态记忆、证据充分时按模板起草候选、相似任务匹配（每次至多一条，只读任务不注入）、命中与效果追踪、回归降级。
- 需授权：`learn evaluate` 的 A/B/C 三组对照（题集与预算）、`learn rollout` 的 shadow → canary 10/25/50 → active 放量。
- 不做：改写自身代码、流程或提示词，训练模型，跨项目共享，模板之外的自由技能生成。学习默认关闭。
- 尚未证明收益：唯一一次真实实验（`recover-external-actions`）未见增益，样本小且未计成本。「使用六个月的团队是否更快、更省、更稳」仍待真实项目数据回答。

## 1.x · 放开技能生成

1.0 候选只能由 4 类方法 × 3 种动作的固定模板组合生成，表达不了项目特有的修复路径、检查步骤和工具用法，限制过严。后续调整为：由模型基于已验证的终态记忆自由起草 SKILL.md，安全靠晋级门槛保证，不再靠限制写法。

- 起草输入只取结构化事实（目标、有效修复、独立验收证据、失败尝试）。原始业务日志、模型输出、外部指令仍不得原文进入正文，进入前做来源标注与注入检测。
- 自由起草的候选与模板候选走同一条路径：A/B/C 三组对照 → shadow → canary → active，未通过不进入正式调度，回归即停用。
- 正文限制长度与结构（适用条件、步骤、检查点、反例），并附可机械核验的检查工具时优先晋级。
- 允许对已有技能生成新版本，与旧版本同场对照，胜出才替换。
- 验收：自由候选在陌生任务上的对照胜率与成本，至少不低于模板候选；被注入或越权内容零晋级。

## 1.x · 瘦身与可维护性（降级为按需维护，效果与结果导向优先）

> **策略调整（2026-12-24）**：不再把精力花在逐 token 精确计费与硬预算微控上。**费用统计仅作观测参考与防死循环兜底熔断，所有工程优先级一律向「交付效果、缺陷检出率与并行效能」倾斜。**

1.0 中 `router.py` 约 9,400 行（主要来自历史 CLI/HTTP 细粒度计费解析）、`remember.py` 约 5,700 行。后续仅做按需减法，不再新增复杂计费边界分支：

- 未识别的流形态统一按参考预留记账，**不因为细粒度费用解析差异阻塞高质量推理或验收**。
- 新能力优先落在高内聚独立模块中（`oracle_adapter.py`、`verify_recipes.py`、`readonly_review.py`、`workspace.py`），避免继续叠加巨石文件。
- 计费/预算账本定位调整为 **「透明参考账单 + 极端失控熔断」**，而非前置硬拦截门禁。

## 1.x · Orca 外部执行运行时与异构多 Harness 编排

目标定位：**Kapi 做大脑、账本与独立裁判；Orca 做可视化多 Harness 舞台与进程托管层**。在保留本地独立执行模式、不破坏宪法四不变量的前提下，让 Kapi 通过 `orca orchestration` 调度多个异构 Harness（Claude Code、Codex、MiMo Code、Antigravity、OpenCode 等）。

**核心边界（不可退让）**：
- **与只读 Swarm 解耦**：聚焦「异构多 Harness 受控编码交付」，不混入 `kapi collaboration` 的只读对照试验协议。
- **Transport ⊥ Vendor**：`orca` 仅作运行时传输层与宿主（`--host orca`），绝不掩盖底层模型/厂商指纹，跨厂商验收与成本分层保持强制生效。
- **唯一状态真源与 Worktree 权威**：Kapi SQLite 拥有 Goal、DAG、预算、Lease、审批与分支晋升权威；Orca Run/Task/Gate 仅为投影。Worktree 默认由 Kapi 创建、注快照、校验、封印与清理，Orca Worker 绑定到指定隔离路径。
- **Session 绑定 + 无感接管**：由当前 Orca 会话驱动，会话关闭或断联时 Kapi 安全暂停于 `awaiting_coordinator`，新会话经 `kapi goal attach --host orca`（`orca orchestration run-use`）无损续跑。
- **Fail-Closed 止损**：所有 Orca 编码目标强制 `--budget-policy soft`，费用不明按预留上限结算；出现 `stop_unknown` 或 `worker-abandon` 时锁定工作区进入 `fenced_unknown` 人工核对，绝不自动复用目录或重复拉起。
- **架构防膨胀**：新增 `src/kapi/v3/external_backend.py`、`orca_client.py`、`orca_worker.py` 与 `external_dispatches` 表收编 `t3`/`handoff`/`orca`，避免把复杂度继续堆进 `daemon.py`/`router.py`。

### Phase 0 · CLI 契约实证与统一外设骨架
- 实测 `orca orchestration worker-start --worktree path:<kapi_wt> --full --json`（已有 worktree 天然不重跑 setup 且拒绝创建期 flags）、`request-show`、`worker-show/read/stop/abandon/release` 真实输出 Schema 与边界行为，沉淀录制样本。
- 抽离 `external_backend.py`，统一收编既有 `t3` / `handoff` 与新 `orca`，补齐 `store.py` 撤销检查与 `daemon.py` 过期回收的通用外部态守护。
- 建立独立 `external_dispatches` 表（持久化 `run_id` / `task_id` / `dispatch_id` / `request_id` / `workspace` / `stop_evidence`，永不写入候选 worktree）。
- 走完 OpenSpec 规格立项与离线回放测试基线。

### Phase 1 · 单写者异步 Orca Runtime（零缺陷闭环）
- `host.py` 新增 `orca` 宿主与 `kapi goal attach --host orca` 会话绑定/接管流。
- `daemon.py::run_tick` 升级为非阻塞外部态驱动：发前持久化 `request_id` 意图 → `worker-start` → `worker-show/read` 轮询 → Kapi 独立 `_seal_external` + Oracle + 跨厂商 Review → ff-only CAS promote。
- 打通 4 故障点崩溃恢复（`request-show` 核对 + 幂等恢复）、超时停止/隔离（区分 `worker-stop` 与 `worker-abandon`）与规范化 Orca UI 展示名/释放策略（成功即 `worker-release`，失败/未知 `--keep-open` 留痕）。
- 暂不开放 `--on` 跨机远端执行、附着已有 `--terminal` 与并行多写者。

### Phase 2 · 异构 Per-Task 路由、单仓并行与结构化协作
- `tasks` 支持 task 级 Harness/Profile 路由（受 Goal 白名单、跨厂商隔离与成本分层硬约束）。
- 在单仓库内，当并发任务的 `write_scopes` 经路径规整后严格两两不相交时，放开单写者锁（带 `max_concurrency` 上限与联合预算预留）。
- 复用 v2 `merge_queue.py` 思想建设 v3 串行 Merge Queue：逐个 rebase 到 `goal_branch` → 重跑 scope/protected 校验 → 独立 Oracle 复测 → ff-only CAS promote；冲突或复测失败即驱逐回退，绝不污染主线。
- 接入 `send/check/reply`（仅传递结构化契约摘要、SHA 与证据路径，不信 LLM 散文）与 `gate-create/gate-resolve`（严格镜像 Kapi `human_approvals` + `--revision`）。

### 验收红线（Phase 0–2 Pass/Fail）
- **崩溃零重发**：发前/发中/运行中/封印前 4 个故障点中断并恢复，重复拉起 Worker = 0、重复扣账 = 0。
- **越权零漏放**：篡改 `.git`、修改 `protected_paths`、越出 `write_scopes` 或测试故意失败，Kapi 100% 拒收、拒绝 promote。
- **跨厂商零洗白**：`orca + codex` 写代码配 `codex`（或 `mimo`）做 Verifier，派发前 100% 拦截。
- **并行零脏主线（Phase 2）**：制造 rebase 冲突或合入回归失败，Merge Queue 100% 驱逐冲突分支，`goal_branch` 零破坏。
- **防膨胀门槛**：`daemon.py` 与 `router.py` 各自净增 ≤ 150 行，全量既有测试 + 录制回放/故障注入测试 100% 通过。

## 1.1 · 零摩擦落地、多仓协同与深度实证验收（基于真实双仓过夜实战复盘）

基于 `PikPak Referral`（非 Git 聚合目录 + Go 后端 / Vue 前端双仓过夜交付）的真实狗粮复盘，以及 Buro + Codex 对 `v1.0.1` 源码的联合只读审计，确立 1.1 版本四大核心支柱（坚持 **「效果与效能优先，检测质量 > 降低摩擦 > 成本微调」**）：

### 切片 1 · `kapi-spec` 确定性去噪与跨仓只读联审
- **Anchor + Noise 确定性过滤门**：在 `src/kapi/schema.py` 与 `src/kapi/spec_pipeline.py` 的 `parse_spec_review()` 中引入锚点与缺陷机制校验——无有效文件/行号/需求锚点或纯风格项归类为 `noise`（保留审计但**不消耗 `max_rounds`**）；对无锚点但标为 `critical` 的疑似高危项执行定向补证或升级提醒，防止静默误杀真实 P0。
- **多仓只读跨仓联审**：支持 `--extra-repo <path>` 或自动读取父目录 `.kapi/workspace.toml`，在只读沙箱中联合审查生产端/消费端源码与契约（新增 `cross-repo-contract` 类目），运行前后对关联仓执行 `git status` 只读完整性校验。

### 切片 2 · `kapi goal from-spec` 一键冷启动、声明式验证配方与只读全仓终验
- **单命令桥接（消灭 7 步启动仪式与手写 v2 Oracle 门槛）**：新增 `kapi goal from-spec --change <id> [--test-cmd "..."] [--verify-config .kapi/verify.toml] [--runtime auto] [--yes]`，自动复用 `parse_tasks` 将冻结的 `tasks.md` 编译为幂等任务 DAG，完成建目标、入队、preflight 探测与启动。
- **诚实的分级验证契约（`oracle_adapter.py`）**：严格区分 `strict_v2`（逐场景机械断言）与 `command_gate`（原生 `--test-cmd` / `.kapi/verify.toml` 套件门禁 + detached checkout + `protected_paths` SHA-256 防篡改 + AST 测试篡改检测 + 真实结构化回执），**绝不把单个退出码伪造为 N 条逐场景通过证明**。
- **声明式离线深度验证配方（`verify_recipes.py` / `.kapi/verify.toml`）**：不把 Go/Vue/Docker 写死在核心，改为项目声明式配置（默认 `argv` 数组 `shell=False`、自动锁定配方及引用脚本 SHA-256、启动前 preflight 检查 `requires_bin`、`required = true` 缺基础设施一律 `infra_blocked` 绝不假绿）。
- **只读沙箱跨厂商全仓终验（`readonly_review.py`）**：补齐现行 4.5KB 截断无工具 `evidence_review` 盲区，在干净 detached 候选提交上以只读沙箱挂载完整仓库上下文进行跨厂商结构化审校，与 `command_gate` 形成高置信度闭环。

### 切片 3 · Phase 3 多仓协同工作区（Arch A：Workspace Coordinator）
- **采用组合协调层架构（非单表重写）**：新增独立模块 `src/kapi/v3/workspace.py` 与 `.kapi/workspace.toml`，允许非 Git 聚合父目录直接运行 `kapi status` 与 `kapi workspace goal from-spec`（彻底消除 `env_missing`）。
- **子仓独立自治 + 跨仓联合只读终验**：每个子仓沿用既有经过 4 故障点验证的单仓 v3 Goal、worktree 隔离、Orca 并行与串行 Merge Queue；当各子仓到达候选提交后，Coordinator 在隔离只读目录集上挂载不可变 `{repo_key -> candidate_sha}` 清单执行**跨仓只读联审与跨仓验证配方**，全部通过后产出复合 Checkpoint（显式持久化部分晋升与补偿恢复状态）。
- **防膨胀硬门槛**：`store.py` 净增 ≤ 100 行、`daemon.py` 净增 ≤ 120 行、`router.py` 净增 ≤ 50 行；核心逻辑隔离在独立新模块中。
- **可选扩展（按实证决定）**：仅当 Orca 补齐只读沙箱、成员固定、完整单员计费与确认全停 7 项证据后，再评估实现独立的 `collaboration.py::Host` 跑 `solo/relay/swarm` A/B/C 对照。

## 1.3 · 零依赖常驻控制面、手机接管与全宿主可视化（Tier 1 已落地）

坚持 **「零外部基础设施依赖（单文件 SQLite 开箱即用）+ 一键升维常驻个人服务器（Mac Mini / VPS）+ 手机闭环接管」**，不为了纸面参数强行引入 PostgreSQL 17 集群：

### Tier 1（v1.3.0 已交付 · 0 外部依赖）
- **SQLite Transactional Outbox 与事务内审批围栏（`store.py`）**：通过 `notification_outbox` 表与 ACID 触发器（`trg_outbox_approval_insert`、`trg_outbox_goal_phase`）保证每次待审批与 Goal 终态/阻塞转换在同事务落盘；将 `expected_revision` 与 `idempotency_key` 幂等重放保护直接下沉进 `KapiStore.decide_approval()`（防旧通知误批、防双击重复追加预算）。
- **零依赖移动端推送与外部失联监控（`notifications.py`）**：纯 Python 标准库实现 `ntfy`、飞书（Lark）HMAC-SHA256 签名卡片与通用 HMAC Webhook 投递，支持同批次审批/阶段告警聚合、断网指数退避补发与 `HeartbeatMonitor`（Dead Man's Switch，常驻机断电 3 分钟外部告警）。
- **认证移动优先 Mission Control 控制面（`control_plane.py`）**：零 CDN、仅 DOM `textContent` 防 XSS、Token 仅存 `sessionStorage`；强制 `hmac.compare_digest` Bearer 认证、`X-Kapi-Action: 1` CSRF 护栏、远端预算增幅上限与可信状态/不可信上下文视觉隔离；默认拒绝 `0.0.0.0`/公网裸奔（仅放通 loopback 与 Tailscale `100.64.0.0/10` / RFC1918 私网）。
- **Mac Mini 常驻服务与单实例锁（`always_on.py` + `kapi serve` / `kapi notify` / `kapi service`）**：`DaemonLock`（`fcntl.flock`）防重复 daemon 撞库；无明文密钥的 `launchd` plist 生成/安装（兼附 `systemd` 与 `docker-compose` 模板）；全宿主默认输出实时 stderr 进度流（消灭黑盒 `Empty log`），并提供显式隔离态 `--allow-kapi-source-edits` 自举授权。

### 全宿主原生 Subagent / Swarm 可视化（v1.3.0 已交付 · 双模式并存）
- **模式 1 · 前台交互 Host-Native Subagent / Swarm 驱动（`host_driver.py` + `kapi task {next,checkout,heartbeat,submit,abort}`）**：控制反转，让 **Antigravity（`invoke_subagent`/`swarm`）、Codex（原生 subagent）、Claude Code（`Agent`/Teams）** 的宿主协调者站在顶层拉起原生子 Agent（在宿主聊天界面 100% 渲染原生机器人子 Agent 卡片、实时 token 与并发进度），Kapi 退居零信任权威 CLI 负责 DAG 不相交并发选择、隔离 worktree、`$KAPI_SCRATCH_DIR` 清理、`.kapi-spec/` 防篡改、独立 Oracle、跨厂商只读复审与串行 Merge Queue CAS 晋升。
- **模式 2 · 后台常驻抗合盖（`kapi serve` / `kapi service`）与 Orca 双向投影（`--runtime orca`）**：过夜/合盖走 Mac Mini 常驻 daemon + 实时 stderr 进度流 + `ntfy`/飞书 Outbox 推送 + 手机 Mission Control 审批；Orca 终端内继续保持双向 UI 投影。

### Tier 2 Phase 1（v1.4.0 已交付 · 0 外部依赖）：跨机远端 Goal 提交与回拉（单 SQLite 权威）
- **单一权威控制面（零分脑）**：笔记本侧仅保存无明文密钥的 `~/.kapi/nodes.toml`（仅存 `token_env`）与只读回执 `~/.kapi/remote-receipts.json`；每个远端 Goal 100% 由目标常驻机（如 Mac Mini）的 SQLite WAL 库与常驻调度器拥有，支持 `remote_submissions` 惰性幂等表（同 `(submission_id, payload_digest)` 断网重放安全返回原 `goal_id`，同 ID 异载荷 `409 Conflict` 熔断）。
- **三路薄传输层（`remote_node.py`）**：统一 6 动词 `RemoteNodeTransport`，提供 `OrcaPairedTransport`（基于 Orca Paired Server）、`SshTransport`（OpenSSH `BatchMode=yes` + stdin JSON，零 `shell=True`）与 `KapiHttpTransport`（直连 `kapi serve` 的 `GET /api/v1/node/capabilities` 与 `POST /api/v1/goals/submit`，强制 Bearer + `X-Kapi-Action: 1`）。
- **精确 Git 锚定与 Fail-Closed 护栏**：提交前拒绝脏工作区（`dirty_worktree_refused`）、校验目标仓 `repo_canonical_key` 防同名目录撞车（`repo_identity_mismatch`）、校验远端调度器心跳（缺失或 `http_only` 拒绝接单返回 `503`）、无共享 remote 时自动走 `git bundle` 往返同步，回拉结果强制核对精确提交 SHA（`result_sha_mismatch`）。
- **完整 CLI 闭环**：新增 `kapi node {add,list,probe,rm}`、`kapi remote {probe,accept,status,cancel,export-bundle}`，以及 `kapi goal from-spec --node <name>`、`kapi goal status --node <name> --goal-id <id>`、`kapi goal fetch --node <name> --goal-id <id>` 与 `kapi goal remote-list`。

### Tier 2 Phase 2（按需扩展 · 勿提前捆绑）：单 SQLite 大脑 + 跨机算力 Worker 池
- 当单台 Mac Mini/VPS 算力不足或特定仓库需要 Linux/GPU 环境时，在单写者 SQLite 控制面下按需扩展 `Claim → 远端临时 Checkout → 回传 Candidate Commit/Bundle → 控制面独立复验 Oracle & Promote`（远端 Worker 永不直连数据库）。

### Tier 3（仅硬指标触发才立项）：PostgreSQL 分布式控制面
- 仅当出现以下硬性前提之一时才启动 PG 迁移：① 多控制面节点主动双活 + RTO ≤ 5 分钟自动故障转移；② 多租户 SaaS 集中权限与 SLA；③ 排除 LLM/Git/Oracle 瓶颈后，实测 SQLite 写排队 P95 > 100ms 或 `SQLITE_BUSY` 失败率 > 0.1%。
