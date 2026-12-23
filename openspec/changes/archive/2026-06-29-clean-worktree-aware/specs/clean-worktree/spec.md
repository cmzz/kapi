## ADDED Requirements

### Requirement: kapi clean 清理孤儿 kapi worktree

`kapi clean` MUST 在清理陈旧 task_log run 的同时，移除悬空的 `kapi/*` worktree 及其分支；但 MUST NOT 移除仍有 in-progress state 的 worktree（可续跑的 run）。

#### Scenario: 孤儿 worktree 被清

- **WHEN** 存在一个 `kapi/*` worktree，其 task_log 无 in-progress state（已陈旧）
- **AND** 执行 `kapi clean`
- **THEN** 该 worktree 被 `git worktree remove`，对应分支被删

#### Scenario: in-progress worktree 保留

- **WHEN** 某 `kapi/*` worktree 的 task_log 有 in-progress state
- **THEN** `kapi clean` 不移除它，也不删其分支
