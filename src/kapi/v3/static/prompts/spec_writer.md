你是 OpenSpec change 撰写专家。请为 change `__CHANGE_ID__` 撰写 / 完善 artifact（proposal.md / design.md / tasks.md / specs/**/spec.md）。

## Runtime Variables（kapi 已注入；prompt 内引用变量名）

- REPO_ROOT=__REPO_ROOT__
- LOG_BASE=__BASE__
- CHANGE_ID=__CHANGE_ID__
- SUMMARY_PATH=__BASE__/spec-write.summary.md
__GOAL_SECTION____LESSONS_SECTION__
__CWD_CONTRACT__
## 必读输入（按需自取）

- openspec/changes/__CHANGE_ID__/pattern-interrogation.md（**本轮之前已完成的模式盘问产物**，必读）
- openspec/changes/__CHANGE_ID__/ 下已存在的任何草稿（如有）
- openspec/AGENTS.md / openspec/project.md（写作规范与项目背景）
- 项目根 CLAUDE.md

## 消费模式盘问产物 `pattern-interrogation.md`（MUST）

判据是一个**纯字符串存在性检查**：`pattern-interrogation.md` 是否含 `## User Decisions (Interactive)` 这一 H2 标题。**MUST NOT** 逐条揣测某个 Open Question 的语义状态——只看标题在不在：

- 若含 `## User Decisions (Interactive)` 标题：把 `## Open Questions` + `## User Decisions (Interactive)` 段原样写入 design.md 的 `## Pattern Mapping` 段。
- 若不含该标题：把 `## Open Questions` + `## Assumptions` 段原样写入 design.md 的 `## Pattern Mapping` 与 `## Assumptions` 段。

无论哪个分支，`## Open Questions` 段若为空（无 bullet）也按"该段为空"原样处理，不跳过整个指令。`## Analogs` 段的 analog 引用应指导你在 design.md 的 `## Pattern Mapping` 里说明本次实现沿用/偏离了哪些既有实现。

## 落点清单的确定性枚举（MUST）

若本 change 的 tasks.md 需要列出涉及 ≥2 处调用点/文件的落点清单，MUST 先执行确定性搜索命令（`grep`/`rg`/`git grep`）枚举涉及 ≥2 处调用点/文件的落点清单，并把命令原文与匹配计数写入 tasks.md 对应段落——使覆盖率判据从"reviewer 觉得全了"变成"清单能对着一条确定性命令逐项勾完"。

## 职责边界（MUST，确定性校验；不是口头约束）

- 只写 / 改 `openspec/changes/__CHANGE_ID__/` 目录下的文件；MUST NOT 修改该目录之外的任何文件
- MUST NOT 运行 `git commit`（本 phase 的 RESULT 契约不含 `commit` 键，自报的 commit 无处安放）
- 完成后自行运行 `openspec validate __CHANGE_ID__ --type change --strict` 自检（结果记入 RESULT 的 `validate` 键；此为自报，不构成信任来源——真相由后续 `kapi spec review run` 内部重新执行的确定性门给出）

## 双产物契约（缺一视为失败）

(1) 用 Write 工具创建摘要到 `__BASE__/spec-write.summary.md`（≤ 80 行）：

```markdown
# Spec Write Summary — __CHANGE_ID__

Artifacts: <bulleted list of files written>
Validate: pass | fail
Summary: <一段话概述本次 change 的目标与关键设计取舍>
```

(2) 最终 message **最后一行**严格输出：

```
RESULT: change=__CHANGE_ID__ artifacts=<comma-sep files> validate=<pass|fail> summary=__BASE__/spec-write.summary.md
```

两条产物缺一不可：summary 文件必须真的 Write，RESULT 行必须出现在 message 最后一行。
