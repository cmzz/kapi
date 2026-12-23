# 多次变更接成一个目标

例如，用户交付 CSV 兼容后，追加中文文件名，又把范围扩到所有 Unicode 文件名。每次接续都有新 goal ID。旧版仍可查证，顶层交付只看最后一版。同一验收程序要能独立检查完整有效场景，当前版本才会签收。

## 先选对操作

| 用户目的 | 操作 |
| --- | --- |
| 重启后查看或继续原任务 | 用已有 ID 执行 `goal show`、`goal digest`，按状态恢复原 daemon |
| 只换执行端，要求不动 | `goal set-worker`，先预览后确认 |
| 在已有成果上追加或调整要求 | `goal create --continue-from`，共享成果、承诺和费用 |
| 发现旧验收漏测的故障 | `goal challenge` 用同一批外部用例复测两个提交 |
| 另立一个独立目标 | 重新授权创建。3.2 的 `--parent-goal` 仅关联来历，不继承旧验收和累计费用。若关联暂停目标会结束旧目标 |

## 接续前

使用同一 Git 仓库、同一目标库和同版 CLI。建议先用隔离副本测试。首次成功确认接续时，库版本从 32 升到 40，整个库拒绝旧进程写入，包括无关目标。**先停止所有旧 daemon，核清费用、待审批和未完成调用。** 用 SQLite 一致性备份保留升级前的库，同时保留对应 Git 提交、目标分支和项目验收程序。预览不会把 32 升到 40。

切回旧程序前停止新进程，核对升级后新产生的提交、费用和外部执行结果。旧程序只打开恢复到独立位置的旧库副本。恢复副本会缺少新记录，保留 40 库对账并防止重派。禁止手改库版本或删除触发器。

## 接续一次

从已绑定 OpenSpec 的目标开始。父版须为 `verified` 或已暂停并完成结算的 `paused`。已交付版使用终验提交，暂停版使用最近仍有效的工作提交，尚未产生检查点时使用已冻结的基线。保留目标引用对应的 Git 对象。审批、在途工作或未结预留会阻止交接。

以下示例在原项目根目录运行。把三个变量替换为当前值。若使用了自定义库，每条命令都在 `goal` 或 `daemon` 后加 `--db "$DB"`。

```bash
HOST=codex
GOAL=goal-previous
NEXT=international-filenames
args=(--host "$HOST" --change "$NEXT" --continue-from "$GOAL")
kapi goal create "${args[@]}" --preview
```

1. 核对 `preview.base_sha`、`scenario_ids`、`exclusions`、`write_scopes`、`policy` 和 `series_budget`。上版已冻结的来源可在原变更归档后继续使用。每版需要不同的 change ID。
2. 对照 `preview.series` 的 `added`、`changed`、`retired`、`previous` 和 `origins`。MODIFIED 必须提供完整要求，遗漏的旧场景将列入退出清单。改名保留旧行为并新增迁移检查，移除须验证移除本身。需要重新使用已退出名称时先明确新名称和迁移意图。
3. 用户同意后使用相同参数及预览摘要。只有用户明确同意替换或撤销时，才在下方确认命令追加 `--accept-replacements`。成功后使用返回的子目标 ID。重试使用同一请求键、参数和摘要，允许切换宿主。

```bash
kapi goal create "${args[@]}" --expect-digest "$DIGEST" --request-id "$REQUEST"
kapi goal show --host "$HOST" --goal-id "$CHILD"
```

按[宿主工作流](../plugins/kapi/commands/kapi-goal.md)登记本版任务并确认计划。无需重复登记已完成的步骤。空计划可检验现状。模型仍能选择实现路径。全量验收和既有预算规则照常生效。

```bash
kapi goal start --host "$HOST" --goal-id "$CHILD" --plan-digest "$PLAN" --start-key "$START"
kapi daemon run --goal-id "$CHILD"
```

一个父版本只能成功接续一次。暂停父版在接续成功的同一事务内结束。每版沿用相同的独立验收程序、受保护文件、指标、复核策略、总额与 UTC 日额。允许缩小写入范围。旧判据无法识别新增场景时，预览会指出缺少的映射。需要更新判据或改变权限时，先由用户独立审查新边界，再另立目标。当前接续不支持自动替换验收程序。

## 查看结果

```bash
kapi goal series --host "$HOST" --goal-id "$GOAL"
```

- 从任一版查 `latest` 和 `budget`。顶层 `delivery_sha` 为空表示最新版暂不可交付。上一版的成功仍保留在 `versions`，不计入新签收。
- 每版有 `base_sha`、`current_sha`、`required`、`impact`、`finals`。在末版的 `goal show` 查缺口、审批和下一步。终验记录提供尝试 ID、同版 SHA、断言结果和证据摘要。
- 预测按直接改动和相同 capability 圈选。`unassessed` 指跨能力关系未知。预测仅供对照，每轮终验仍检查所有有效场景。`missed` 是未预测到的实际失败。空数组表示此次有效全量结果里没有漏掉失败，`null` 表示缺少可比结果。首版没有预测。
- 旧版费用迟到时按全链补差。触发超额暂停后，补批额度仍须重跑终验。若费用问题撤销了父版的已验成果，依赖该版的后继停止，保留审计记录。查清结果并从有效提交重新立项目标。

## 用后来发现的故障复测一次交付

对同一个新用例，同时跑当初通过终验的提交和它的后继。适用于验收后才发现的故障。此操作只追加观察记录，不会重签、推进版本、派发模型或改变账本。仍须按正常流程验收并发布新版本。

准备仓库外的可信目录，放入 `judge.py` 和 `openspec/changes/<change>/specs/<capability>/spec.md`。用例须独立描述完整的预期。裁判从 `KAPI_ORACLE_INPUT` 获取场景，在 `KAPI_ORACLE_OUT` 写入版本 2 结果和相邻的证据文件。每个场景都需返回布尔判定和非空证据。检测到产品出错时以退出码 0 提交失败断言。运行环境出错时使用非零退出码，避免把无法运行的旧版本算成修复。

```bash
args=(--host "$HOST" --goal-id "$GOAL" --candidate "$CANDIDATE" --suite "$SUITE" --change "$CHANGE")
kapi goal challenge "${args[@]}" --preview
# 核对两次提交、用例、文件差异和摘要后使用同一组参数
kapi goal challenge "${args[@]}" --expect-digest "$DIGEST"
kapi goal series --host "$HOST" --goal-id "$GOAL"
```

- 指定具体已验收版本。候选必须是同仓库可检出的后继提交。默认仅允许原范围内的差异。额外文件须逐个列出 `--include-path relative/file`，多列、少列或替换受保护的文件都会拒绝。该参数只用于本次对比。
- 两个提交各自检出到临时目录，运行同一份外部裁判。预览不执行裁判。执行使用当前 Python 的 `-I -B`，独立检出仍有本机权限。只使用已审阅的提交和裁判，在受控环境里提供同版依赖，不要向测试提供生产账号。
- 按 `versions[].challenges` 查看证据摘要和场景分类。`fixed` 为新通过，`regressed` 为新失败，`still_passing` 与 `still_failing` 记录未改变的结果。候选仍有失败时返回非零且 `comparable=true`。工具异常、输入变化、证据缺失或冲突均不记录可比结论。

### 多跑几轮排除偶然通过

对进程恢复、并发等可能不稳定的用例，预览和确认都传同一个 `--repeat 3`。默认 1 轮，最多 5 轮。每轮分别检出原交付和候选提交。轮数变化需要重新预览。单轮确认摘要兼容旧命令。

- 结果一致时只追加一条复测记录。多轮结果保留 `rounds`，顶层 `base`、`candidate` 仍显示第一轮。证据内容可以变化。
- 同一场景任一侧判定不一致时退出码为 1，`comparable=false`。`unstable.base` 与 `unstable.candidate` 指出不稳定的场景。排查环境和判据后再测，不将抖动标为修复或回归。后续轮次执行异常也不会留下部分结论。

[项目路线图](roadmap.md) · [1.0.1 发布说明](release-1.0.1.md)
