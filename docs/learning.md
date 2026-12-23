# 项目私有学习与试用（Remember + Improve · Opt-in）

适用于 Kapi 1.0+。目标是将多次交付中得到独立支持的工作方法交给下一次相似任务。默认关闭。一个真实项目目录对应一份配置和一个角色，切换模型、适配器、角色或项目后需重新满足条件。

## 用零模型额度开始

在目标项目中选定已有的执行配置，命令中的 `$REPO` 是该项目根目录。默认使用项目目标库。若目标使用了自定义库，在 `learn` 和子命令之间传相同的 `--db "$DB"`。

```sh
kapi learn enable --repo "$REPO" --profile codex --role worker --total 0
kapi learn drain --repo "$REPO"
kapi learn history --repo "$REPO"
kapi learn status --repo "$REPO"
kapi learn show --repo "$REPO" --candidate "$ID"
```

- 守护进程记录每次任务及目标终态。总结队列独立消费，重启后补齐，`drain` 也可单独处理一批。暂停不结案。终验未绑定、空场景、重复重试、孤立的自评和缺少有效来源的总结均不足以生成候选。
- 有效来源须来自同一项目并绑定独立终验。两项独立任务重复成功，或完整前后对照证实改进，才自动起草。初版固定四类方法和三种已验证动作，按模板组合纯文字。业务日志、模型输出、外部指令不会成为技能正文。候选以 SKILL.md 内容存放在私有库，宿主不会扫描到它。
- `show` 中的 `evidence` 是冻结的证据摘要，`related_sources` 展示后来同类来源。撤回实际来源会让该版本失效。另有足够独立来源时允许重新起草，仍须另行验证。此路径不能复活主动禁用的版本。
- `history` 返回事实、纠正和处理结果。`status` 展示等待量、可用版本、试验、未结算预留、最近 100 条匹配和派发。匹配按任务、角色、配置和原因保留最近一次。观察到的派发费用已属于业务账，不能再作为学习费用重复扣除。费用缺失保留未知。

## 只给确定的试验授权

先看[执行环境、程序和题集要求](skill-trial.md)。单项按候选执行可用 `learn trial`。需要先设定一类任务再离开时，另有一次性登记。先将三个预算变量分别设为授权的美元总额、日额和单项上限。角色、执行配置和题集须与首条命令匹配。

```sh
kapi learn enable --repo "$REPO" --profile codex --role worker --total "$TOTAL" --daily "$DAILY" --per-skill "$PER_SKILL"
kapi learn enroll --repo "$REPO" --method recovery --action verified-change --suite "$SUITE"
kapi learn enroll --repo "$REPO" --method recovery --action verified-change --suite "$SUITE" --expect-digest "$CONSENT"
kapi learn work --repo "$REPO" --watch
```

先独立复核预览中的正文、程序、判据、执行配置、范围和最大费用，确认时填写 `consent`。可重复传入 `--action`，动作集合必须与自动候选完全一致。登记 14 天内有效。单独的学习进程不阻塞交付进程，约每 15 秒检查。省略 `--watch` 仅检查一次。等待提交任务结束后，核对版本与来源再原子认领并预留。活跃交付优先，新目标到来时停止后续试验调用。普通 daemon 不会自行运行外部试题程序。机器上没有运行学习进程时，登记保留到下次执行或过期。

项目总额、UTC 日额、单候选余额均须足够。预算不足、费用未明时保留待办。费用中断时先查真实账单，租约过期后用 `kapi learn reconcile --repo "$REPO" --digest "$DIGEST" --actual "$AMOUNT"` 对账。对账不改变效果结论。一次正式试验占用该版本的机会，无法改指标重试。研究模式和控制组平局均无权晋级。

## 装入、反证和停止

每个方法、角色和执行配置组合最多启用一个版本。每次派发最多加入一条建议。工作进程在预留前匹配、发送前重新核实。首次由宿主做规划时，只有可确认相同规划配置的宿主才能调用 `kapi learn plan --repo "$REPO" --goal-id "$GOAL_ID" --profile "$PLANNER"` 取建议。未证实的宿主跳过。内置重规划自行匹配。交接端和裁判不会继承建议。

`offered` 只说明材料已提供，`matched` 表示已组装提示，`loaded` 表示派发有回执，`uncertain` 表示是否发出不明。全部保留行为未知，直到有可查的独立行为凭据。阶段通过不会反向证明技能有用。已装入或不明的目标不计为生成同类技能的独立正例。

```sh
kapi learn stop --repo "$REPO" --candidate "$ID"
kapi learn stop --repo "$REPO"
```

第一条停用指定版本。第二条停止项目后续学习、排队和装入，已有调用仍需结算。连续两次失败、独立交付反证或来源撤回时，优先采用有有效证据的上一版，否则撤掉提示。30 天未被装入的试用版转冷。关闭后保留取证和费用记录。可用 `kapi learn legacy --result "$RESULT_JSON"` 只读总结旧版 2.x 的归档或结案结果，不创建目标库，不回写旧项目经验。
