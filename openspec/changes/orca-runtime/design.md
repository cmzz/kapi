# Design · Orca 外部执行运行时与异构多 Harness 编排

## Context

Kapi 1.0.0 的 v3 控制面（`src/kapi/v3/store.py` 4128 行、`daemon.py` 4563 行、`router.py` 9420 行）提供持久目标、独立 Oracle 验收、隔离 worktree 与预算账本。既有外部执行仅以硬编码特判支持 `t3` 与 `handoff`（`daemon.py:1467`、`store.py:1858`），且默认强制单写者锁与单 Goal 级 `generator_profile`。
实测本机 Orca CLI v1.4.320 具备 `orca orchestration` 全套原语（`run-create/use/show`、`task-create/update/list`、`worker-start/show/read/stop/abandon/release/keep-open`、`request-show`、`send/check/reply`、`gate-create/resolve`），但存在以下实证硬约束：
1. 非 Orca 终端调用编排命令返回 `no_active_sender_terminal`，必须绑定活跃终端句柄（`ORCA_TERMINAL_HANDLE` 或 `--from`）。
2. `worker-start --worktree path:<existing_wt>` 要求目标路径已被 Orca 识别（仓库已 `orca repo add` 且开启 `--external-worktree-visibility show`），且对已有 worktree 拒绝传入 `--setup`/`--name`/`--repo`/`--base-branch`/`--display-name`（现有 worktree 天然不重跑 setup，`--display-name` 落在 `task-create`）。
3. `worker-start` 未观察到 turn 时默认 exit 0，必须传 `--full --json`；`request-show` 返回 `absent` 不证明未生效；`worker-stop` 可能返回 `stop_unknown`；`worker-abandon` 仅 fence 不杀进程；`worker-read` 有界输出不可作完整计费。

## Goals / Non-Goals

**Goals**:
- 抽离统一外部异步后端协议，收编 `t3` / `handoff` / `orca`，并严格限制 `daemon.py` 与 `router.py` 各自净增 ≤ 150 行。
- 实现可崩溃恢复、零重复派发、零重复记账、Fail-Closed 止损的 Orca 异步执行运行时。
- 实现 `--host orca` 与 `kapi goal attach --host orca` 会话接管。
- 实现 Per-Task 异构 Harness 路由、严格不相交 `write_scopes` 并行派发、v3 串行 Merge Queue、结构化消息桥与 Gate 镜像。

**Non-Goals**:
- 不接入 `kapi collaboration` 只读对照试验。
- 不实现多仓库 Goal Manifest（已排入 Roadmap Phase 3）。
- 不支持 `--on` 跨机远端执行或附着已有 `--terminal`。

## Decisions

1. **模块拆分与防膨胀边界**
   - 新增 4 个职责单一的小模块：`external_backend.py`（协议与注册表）、`orca_client.py`（版本化 CLI JSON 传输与工作区注册校验）、`orca_worker.py`（生命周期、4 故障点恢复、消息与 Gate 镜像）、`merge_queue_v3.py`（路径规整不相交校验、并行调度选择与隔离 rebase + 复测合入）。
   - 替代方案：直接往 `daemon.py` / `router.py` 塞 `if external_kind == "orca"` 分支。否决理由：违背 1.x 瘦身路线且容易漏掉撤销/超时守护。
2. **Worktree 所有权留在 Kapi**
   - Kapi 继续负责 `_create_attempt_worktree`、`_verify_isolated_worktree_gitdir`、`contracts.expose_snapshot`、`_seal_external` 与 `_cleanup_worktree`；`OrcaClient.ensure_workspace` 在派发前确保仓库注册并开启外部 worktree 可见性，再以 `--worktree path:<wt>` 启动 Worker（不传创建期 flags）。
   - 替代方案：由 Orca 创建并回收 worktree。否决理由：破坏 `.git` 防篡改校验与发前快照注入，且自动回收会导致验收丢现场。
3. **发前持久化 + 独立外设表（`external_dispatches` / `orca_bindings` / `orca_gates`）**
   - 保持 `goals`/`attempts` 变更极小，新增 3 张独立 SQLite 表（向后兼容现有 `user_version` 与 `writer32/40` 触发器）。所有外部标识与收据严格落 SQLite，绝不写入候选 worktree。
   - 派发状态机：`intent` → `starting`（落 `dispatch_sent_at` 后调用 CLI）→ `running` → `settled_ok` / `settled_failed` / `fenced_unknown` → `stopped` / `released`。
   - 崩溃恢复：若 `dispatch_id` 为空且 `dispatch_sent_at` 为空，安全 `$0` 失败 `orca_not_dispatched`；若 `dispatch_sent_at` 已写，先查 `request-show`，`completed` 则采用、`pending` 则延迟重试、`absent` 时补查 `worker-list --run` 核对是否已挂到对应 `orca_task_id`，仍无证据则 fail-closed 标 `external_result_unknown` 绝不盲目重发。
4. **Transport ⊥ Vendor 与 Per-Task 路由**
   - `tasks` 表新增可选 `generator_profile` 列；未设置时继承 `goal.generator_profile`。每次建任务与派发前都对有效 profile 执行 `assert_cross_vendor(task_profile, goal.verifier_profile)`、成本分层检查及 `budget_policy == "soft"` 检查。
   - `orca_client.py` 仅将合法 Kapi profile 映射到 Orca agent ID（如 `claude`、`codex`、`mimo-code`、`antigravity`、`opencode`、`cursor`、`dsh`、`zcode`），绝不以 `orca` 替代 `generator_vendor`。
5. **不相交 `write_scopes` 并行与 v3 串行 Merge Queue**
   - `scopes_disjoint(a, b)` 将路径规范化为 POSIX 相对路径；空列表或根路径 `.` 视为全仓独占（与任何范围冲突）；前缀包含（如 `src/api` 与 `src/api/auth.py`）视为重叠。
   - 当 `goal.max_concurrency > 1` 且并发代码任务 `write_scopes` 严格两两不相交时，`store.reserve_attempt` 放开单写者锁；当 `max_concurrency == 1` 时完全保持既有行为。
   - 候选提交进入合入时，在 `_goal_git_lock` 下检查是否可直接 ff-only 晋升；若已分叉（因并行兄弟先合入），在临时隔离 worktree 执行无钩子 `git rebase <goal_branch>` → 复检 `write_scopes` 与 `protected_paths` → 独立清洁检出重跑 Oracle → ff-only CAS 晋升；冲突或回归直接驱逐并留痕，`goal_branch` 零污染。
6. **会话断联与 Gate 镜像权威**
   - 遇到 `no_active_sender_terminal` 或句柄失效时，Kapi 暂停目标并记 `blocked_code='awaiting_coordinator'`，保留所有在途候选与预留；新会话通过 `kapi goal attach --host orca` 调用 `orca orchestration run-use` 重新绑定并恢复。
   - Orca Gate 仅作为 Kapi `human_approvals` 的投影，必须先在 Kapi 完成带 `--revision` 的审批提交，再调用 `gate-resolve`。

## Risks / Trade-offs

* **[Risk] Orca CLI 版本升级导致 JSON 字段漂移** → Mitigation：`orca_client.py` 集中做严格响应校验与字段归一化，并用真实录制 JSON 做契约回归测试；未知结构 fail-closed。
* **[Risk] `stop_unknown` / `worker-abandon` 背后仍有活写者** → Mitigation：设置 `worktree_locked=1`、`lifecycle_state='fenced_unknown'`，禁止自动清理或复用目录，保守扣留预留额并挂起人工核对。
* **[Risk] 并行任务合入时重跑 Oracle 耗时增加** → Mitigation：仅当 `goal_branch` 相对 `base_commit` 发生推进（真实分叉）时触发隔离 rebase 与复测；无分叉时走原 ff-only 零开销路径。

## Migration Plan

增量前向迁移：新建 `external_dispatches`、`orca_bindings`、`orca_gates` 三张表，向 `goals` 追加 `execution_runtime` / `max_concurrency` 列、向 `tasks` 追加 `generator_profile` 列，全部带默认值且不改变现有 `user_version`（保持 32 / 40 兼容），旧目标零迁移成本。关闭 `--runtime orca` 时行为与 1.0.0 完全一致。

## Open Questions

* 未来 Phase 3 多仓库（Multi-Repo Goal Manifest）的跨仓原子/补偿晋升协议将另立独立 OpenSpec 变更。
