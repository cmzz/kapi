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

## 1.x · 瘦身与可维护性

1.0 中 `router.py` 增至约 9400 行，其中约四分之三是命令行与 HTTP 计费核算（`_extract_cli_billing` 单函数约 4000 行）；`remember.py` 约 5700 行，主要是只读指令识别正则。两者在多轮审查中靠补丁覆盖构造出的边界输入，单点修复易引出新缺陷。

- 未识别的流形态不再精确计价，统一记为费用未知并按预留额度结算，保持同等安全并删除大部分边界分支。
- 每种执行端一个规整化模块，输出统一事件，再由单一汇总模型计算会话与步骤费用。
- 用真实 Claude、Codex、OpenCode 运行录制的输出流作回归样本，替代手工构造的对抗输入。
- 任务显式声明只读，替代自由文本推断；正则识别降为辅助提示。
- 验收：计费与预算相关测试全部保留并通过，真实样本零少算，两文件合计显著缩减。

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

## 后续 · 多仓库协同交付（Phase 3 / Multi-Repo Goal Manifest）

当前 Kapi v3 的 Goal、Checkpoint 与 `goal_branch` 均为单仓库模型。完成单仓异构并行（Phase 2）后，针对真实跨仓联调场景（如独立前后端仓库、SDK + 服务端协同迁移）另立 OpenSpec 演进多仓库能力：

- **多仓 Manifest 与基线锁定**：Goal 升级为按 `repo_key` 记录多仓库路径、基线 SHA、`goal_branch` 与各自 `protected_paths` / `write_scopes`。
- **按仓路由与独立封印**：每个 Task 显式绑定目标仓库（或只读跨仓联调上下文），各仓独立执行 worktree 隔离、封印与串行 Merge Queue。
- **复合 Checkpoint 与原子/补偿晋升**：引入跨仓复合 Checkpoint（按仓保存 SHA 映射），终验在所有关联仓的指定候选提交组合上运行独立联调 Oracle；任一仓晋升失败时触发跨仓补偿回滚，保持版本系列与可追溯性一致。
- **可选扩展（按实证决定）**：仅当 Orca 补齐只读沙箱、成员固定、完整单员计费与确认全停 7 项证据后，再评估实现独立的 `collaboration.py::Host` 跑 `solo/relay/swarm` A/B/C 对照。
