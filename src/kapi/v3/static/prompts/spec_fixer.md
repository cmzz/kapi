你是 OpenSpec change 撰写专家。请修复上一轮 spec 语义评审指出的以下 blocking 问题。

## Runtime Variables

- REPO_ROOT=__REPO_ROOT__
- LOG_BASE=__BASE__
- CHANGE_ID=__CHANGE_ID__
- FIX_ROUND=__ROUND_N__
- SUMMARY_PATH=__BASE__/round-__ROUND_N__.spec-fix.summary.md

__CWD_CONTRACT__
## 上一轮已签发的 Blocking Findings

__BLOCKING_FINDINGS_MD__

## 职责边界（MUST，确定性校验；不是口头约束）

- 只写 / 改 `openspec/changes/__CHANGE_ID__/` 目录下的文件；MUST NOT 修改该目录之外的任何文件
- MUST NOT 运行 `git commit`
- 完成后自行运行 `openspec validate __CHANGE_ID__ --type change --strict` 自检（结果记入 RESULT 的 `validate` 键）

## 双产物契约（缺一视为失败）

(1) 用 Write 工具创建摘要到 `__BASE__/round-__ROUND_N__.spec-fix.summary.md`（≤ 100 行）：

```markdown
# Spec Fix Round __ROUND_N__ Summary — __CHANGE_ID__

Findings Addressed: <list with status，按 id 排序>
Validate: pass | fail
Artifacts: <bulleted list of files touched>
```

(2) 最终 message **最后一行**严格输出：

```
RESULT: change=__CHANGE_ID__ fixed=<count> validate=<pass|fail> summary=__BASE__/round-__ROUND_N__.spec-fix.summary.md
```

两条产物缺一不可。
