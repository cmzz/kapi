# Orca 外部执行运行时与异构多 Harness 编排

## Why

Kapi 1.0.0 具备持久目标、独立防作弊验收、工作区隔离与硬/软预算账本，但 v3 控制面目前仅支持同步单任务派发（`ready[0]`）、单一 Goal 级执行端配置与单写者锁，难以复用 Orca 托管的多种交互式编程 Harness（Claude Code、Codex、MiMo Code、Antigravity、OpenCode 等）进行按任务分层路由与并行协同。我们需要在完整守住 Kapi 宪法四不变量的前提下，将 Orca 接入为一等外部异步执行运行时与宿主交互台。

## What Changes

* 新增统一外部异步执行后端协议与 `external_dispatches` 持久化绑定表，收编既有 `t3` / `handoff` 与新 `orca` 运行时，消除 `store` 与 `daemon` 中的硬编码外设特判。
* 新增版本化 Orca CLI JSON 传输客户端与 Orca Worker 运行时，支持发前落盘意图、`request-show` 幂等恢复、`worker-show`/`worker-read` 轮询、`worker-stop` 与 `worker-abandon` 严格区分及 `fenced_unknown` 工作区锁定。
* 扩展 Host 与 CLI 接入：支持 `--host orca`、`goal create --runtime orca --max-concurrency N`、`goal add-task --generator <profile>` 与 `goal attach --host orca`（会话断联后经 `run-use` 无感接管）。
* 实现 Phase 2 异构多 Harness 单仓并行调度与 v3 串行 Merge Queue：在并发任务 `write_scopes` 严格两两不相交时放开单写者锁，合入段串行执行隔离 rebase、范围与保护文件复核、独立 Oracle 复测与 ff-only CAS 晋升（冲突或回归自动驱逐）。
* 新增 Orca 结构化消息桥接（`send`/`check`/`reply`，仅传递结构化契约、提交号与证据路径）与 Decision Gate 镜像（`gate-create`/`gate-resolve`，严格镜像 Kapi `human_approvals` 与 `--revision` 校验）。

## Capabilities

### New Capabilities

* `orca-runtime`: Kapi 通过 Orca CLI 异步调度多 Harness Worker、执行崩溃恢复、预算止损、异构并行 Merge Queue、结构化消息与 Gate 镜像的完整契约。

### Modified Capabilities

（无既有 spec 需求变更；保留本地 `local` 执行模式与既有 `t3`/`handoff` 行为完全兼容。）

## Non-Goals

* 不将 Orca 编码编排混入 `kapi collaboration` 只读对照试验，不要求实现 `collaboration.py::Host` 协议。
* 本变更不引入多仓库（Multi-Repo Goal Manifest）模型；跨仓协同保留在 Roadmap Phase 3 另行立项。
* 不将工作区创建、回收、调度权或验收签收权让渡给 Orca；不支持隐式 `--on` 跨机远端执行或附着已有 `--terminal`。
* 不支持无人值守后台 daemon 脱离 Orca 终端会话长期自持 Run；不支持共享同一文件的自由多写者；不编写 Orca transcript 精确计费正则。

## Impact

涉及 `src/kapi/v3/` 新增模块（`external_backend.py`、`orca_client.py`、`orca_worker.py`、`merge_queue_v3.py`），对 `store.py`、`host.py`、`cli_v3.py`、`daemon.py`、`router.py` 做最小切口接入（`daemon.py` 与 `router.py` 各自净增不超过 150 行），同步更新 `plugins/kapi/skills/kapi-goal/SKILL.md` 及对应测试套件 `tests/test_v3_orca_*.py`。关闭 `--runtime orca` 时本地默认路径保持零行为变化。
