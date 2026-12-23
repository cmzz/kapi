# 持久目标与独立验收

## Why

长时间的工程任务需要跨会话保留目标、尝试、预算和验收结果。重启或换宿主后，应能查询已确认的结果和未完成工作。

## What Changes

- 引入 SQLite 持久目标、任务依赖、尝试租约和费用预留。
- 在隔离工作树派发任务，由独立程序验证候选提交。
- 保留原有的逐项变更流程。

## Non-Goals

不在 CLI 内部署系统级服务，不代替项目决定授权、合并或发布。

## Capabilities

### New Capabilities

- `kapi-durable-goal` 记录跨进程执行与验收的基础约束。

## Impact

影响 `kapi goal`、`kapi daemon` 及执行适配器。后续版本的验证与预算约束见[外循环规范](../kapi-3-1/proposal.md)。
