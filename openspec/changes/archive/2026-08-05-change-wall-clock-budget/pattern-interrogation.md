# Pattern Interrogation — change-wall-clock-budget

## Analogs

### A. 已有的单次 agent 调用超时预算（同构但不同层级，需与 per-change 累计预算辨析关系）

- `src/kapi/agent.py::TIMEOUT_BASE_SEC_DEFAULT/TIMEOUT_MULTIPLIER_DEFAULT/TIMEOUT_MAX_SEC_DEFAULT/TIMEOUT_EXHAUSTED_AT_RETRIES`（base 1800s、mult 1.2、上限 3600s、5 次记账后 exhausted）
- `src/kapi/agent.py::_compute_budget(retries, base, mult, max_sec)` —— 渐进退避的纯函数核心
- `src/kapi/agent.py::timeout_budget()`（`kapi agent timeout-budget`，纯查询，返回 `{timeout_sec, retries, exhausted, max_reached}`）
- `src/kapi/agent.py::record_timeout()`（`kapi agent record-timeout`，递增 `progress[seq-1].phases.<phase>.timeout_retries`，返回下一次预算）
- 调用现场：`plugins/kapi/commands/kapi-run.md` 第 251-286 行（3a Implement 段）——spawn 前先 `kapi agent timeout-budget`，`exhausted=true` 则直接以 `--trigger agent-timeout-exhausted` 转 auto-decide，不再 spawn；未耗尽则用 `TIMEOUT_SEC` spawn，超时后 `kapi agent record-timeout` 记账再判断是否重派。
- **关系判定**：这是**单次 agent 调用**级别的预算（每次 spawn 前查询、每次超时后递增），落点是 `progress[seq-1].phases.<phase>.timeout_retries`（每个 phase 独立一份retries 计数）。本 change 要加的是**单 change 跨所有 phase 的累计墙钟**，是更高一层的聚合概念，二者不是同一个字段、不应合并成同一个 retries 计数器，但**触发点形状高度同构**（都是"调用前查预算→超时/超限则转 auto-decide 决策点，不再继续"），caller 侧的判空/异常处理模式（exit code + `.ok` + 字段类型校验，任一失败保守停止）应复用。

### B. Phase 计时落点（累计墙钟的数据来源）

- `src/kapi/pipeline.py::_do_phase_enter()`（写 `progress[seq-1].phases.<phase> = {status:"in-progress", started_at, started_ms}`）
- `src/kapi/pipeline.py::_do_phase_exit()`（计算 `duration_ms = done_ms - started_ms`，写回 `phases[phase]`，并 `_telemetry.emit_phase_exit(...)`）
- `docs/cli.md` §3（`kapi phase enter` / `kapi phase exit`）——对外契约与上面代码一致
- **结论**：`progress[seq-1].phases` 字典已经是每个 change 每个已完成/进行中 phase 的 duration_ms 权威落点，累计墙钟的计算**不需要新的记账写入点**，只需要一个"对该 change 已落盘的 `phases` 求和"的读操作——但求和逻辑目前**已经重复实现了两处**（见下条 C），累计预算的判定函数应与之对齐或复用，而不是第三次重新实现。

### C. 已有的"对某 change 的 phases 求和"实现（重复两处，累计预算是第三处，需要决策是否收敛）

- `src/kapi/state.py::_total_duration_ms(phases)`（第 204-212 行，供 `render_state_md` 渲染 state.md 摘要用）
- `src/kapi/spec_report.py::_total_duration_ms(entry)`（第 93-102 行，供单 change 收尾报告 `spec.report` 事件的 `total_duration_ms` 字段用）
- 两处逻辑逐字同构：`sum(v.get("duration_ms") for v in phases.values() if not None)`，只是一个吃 `phases` dict、一个吃 `entry` 再取 `.get("phases")`。
- **含义**：这两处都是**事后展示/收尾报告**用途，不是运行中的**门禁**（不会阻止流程继续）。本 change 需要的是运行中的实时门禁——在决定是否进入下一个 phase 之前算出累计值并与预算比较，这是一个新的调用时机，不能只是复用既有函数不加调用点。

### D. auto-decide 触发器范式（budget-exhausted 应作为新 trigger 接入的既有骨架）

- `src/kapi/auto_decide.py::VALID_TRIGGERS`（目前 10 个值，`stale`/`max-rounds`/`agent-timeout-exhausted`/... 均不含任何 `budget` 相关词）
- `src/kapi/auto_decide.py::_decide()` 第 159-167 行 `agent-timeout-exhausted` 分支：直接 `action=skip, set_status=skipped-auto, reason="agent-timeout-exhausted-oversized"`，不给 continue-retry 机会——这是**预算耗尽类 trigger 的标准形态**（不同于 `implementer-failed` 等软失败 trigger 会先给一次 retry）。新增 `budget-exhausted` trigger 的 `_decide` 分支应参照此形态：直接终态 skip，不重试（累计预算耗尽后"再试一次"没有意义，因为累计值不会因重试而下降）。
- `src/kapi/telemetry.py::_CAGE_DEFS`（第 545-571 行）：`agent-timeout-exhausted` 已作为 `auto_decide.decision` 系列的一个 cage 登记（`has_data=True`），`timeout-budget`/`record-timeout` 作为独立事件种类以 `has_data=False` 占位登记但尚未真正 emit。新增 `budget-exhausted` 大概率需要同时在 `_CAGE_DEFS` 登记一条（`kind="auto_decide.decision", trigger="budget-exhausted"`），并按 "预算耗尽必须可观察" 的用户诉求补一条独立的 telemetry 事件种类（类比 `agent.timeout_budget`/`agent.record_timeout` 那两条待接线登记）。
- **强约束（已有确定性守卫，非口头）**：`tests/test_auto_decide_trigger_contract.py` 用静态扫描比对 `plugins/kapi/commands/kapi-run.md` 中所有 `--trigger` 字面值与 `auto_decide.VALID_TRIGGERS`，任何新增 trigger **必须**同时出现在两处，否则该测试失败（第 73-76 行 `drifted = candidates - VALID_TRIGGERS`）。design 阶段必须显式规划 kapi-run.md 里 `budget-exhausted` 的调用现场文案，不能只改 Python 侧。
- `openspec/specs/auto-decide-trigger-contract/spec.md`、`openspec/specs/coder-timeout-budget/spec.md` —— 后者是"加一个新 trigger + 一个新预算查询/记账 CLI 对"的完整 spec 样板（Requirement + 3 个 Scenario 的粒度），本 change 的累计墙钟 spec 应参照其结构（"MUST 受 XXX 约束" + "触发决策点" + "正常完成不受影响"三个 Scenario 骨架）。

### E. needs-user-decision 收敛范式（"停下来"应落成的具体状态转移）

- `src/kapi/pipeline.py` 第 1720/1729/1753/1770/1790/1805/1841 行：各类失败均以 `progress_updates={"status": "needs-user-decision", "reason": "<trigger-derived-string>"}` 收尾，reason 字符串风格统一为 `"<trigger>-<细分场景>"`。
- `plugins/kapi/commands/kapi-run.md` 第 292/309/417/430 行：主 session 检查 `record` 返回的 `.status == "needs-user-decision"`，一律"立即进 3d，不继续 review/archive"——这正是用户诉求"超限时 MUST 停下来...MUST NOT 自动继续下一轮"的既有落地范式，budget-exhausted 应复用同一条控制流分叉，而不是发明新的状态机分支。
- `src/kapi/state.py::VALID_PROGRESS_STATUS`（第 77-86 行）已包含 `needs-user-decision`，**不需要新增状态值**，只需要新的 trigger + reason 字符串。

### F. 待拆除机制：category_recurrence_after_sweep_claim 自报（本 change 第二部分）

- Spec 权威定义：`openspec/specs/coder-category-streak-sweep/spec.md`（全部 5 个 Requirement、11 个 Scenario；其中「自报扫描声明的确定性复现检测」「存在复现信号的 category 在下一轮 fix prompt 无条件强制穷举清单」两个 Requirement 是复现自报机制本身，「连续同 category 达阈值触发强制穷举落点清单」等其余 3 个 Requirement 是"连续 streak 强制穷举"——**这是另一套独立机制，不在拆除范围内**，二者共享同一个 spec 文件但语义不同，design 阶段必须显式切割，不能整份删除）
- 计算实现：`src/kapi/trend.py::category_streaks()`（streak，保留）vs `src/kapi/trend.py::recurred_categories()` / `recurred_category_names()`（复现判定，拆除对象）
- 消费点 1（prompt 渲染）：`src/kapi/coder.py` 第 433-455 行 `streaks = _trend.category_streaks(phases)` / `recurred = _trend.recurred_category_names(phases)` → 传给 `src/kapi/templates.py` 的 `category_streaks=` / `recurred_categories=` 参数（第 258-282 行），后者渲染"复现信号（unsubstantiated...）"文案段（第 213-282 行区间）
- 消费点 2（phase-exit 现场重算 + emit）：`src/kapi/pipeline.py::_do_review_phase_exit_and_trend()` 第 427-460 行区间，`recurred_before`/`recurred_after` 差集算出 `new_recurrences`，随后（继续读取该函数尾部）emit `category_recurrence_after_sweep_claim` telemetry 事件
- telemetry 事件 schema 登记：`src/kapi/telemetry.py` 第 137-140 行 `_REQUIRED_FIELDS["category_recurrence_after_sweep_claim"]`
- 消费点 3（spec-report 收尾判定）：`src/kapi/spec_report.py::_verify_categories_scanned()` 第 226-269 行，`recurred` 非空则 verdict 强制为 `unsubstantiated`（优先级高于 warn），`_aggregate_verdict()` 第 271-278 行把 `unsubstantiated` 列为最高优先级
- 消费点 4（跨 change lessons 前馈）：`src/kapi/lessons.py` 第 8/90/119/153/177/182 行，`categories_scanned` 是喂给下游 change 的 lessons 提取字段之一——**注意**：`categories_scanned` 本身（fixer 自报"扫过哪些类别"）是 RESULT 契约字段，用户诉求要拆的是"复现监管"（`recurred_categories`/`unsubstantiated` 判定链路），design 阶段需明确 `categories_scanned` 字段本身是否连带拆除还是保留（lessons 前馈等其它消费方还在用它，且它本身只是自报事实记录，不是监管判定）
- prompt 契约文案：`plugins/kapi/agents/kapi-coder.md`、`src/kapi/templates.py` 第 322/379/385 行 `RESULT` 行里的 `categories_scanned=<list>` 字段说明
- hook 校验：`plugins/kapi/hooks/verify-subagent-result.sh`（需核对是否校验 `categories_scanned` 字段存在性，若是则拆除时需同步改）
- **拆除边界基准**：`openspec/specs/cage-retention-policy/spec.md` 已裁决 `verify-tests-rerun` 笼子 retained（本 change 明确 MUST NOT 触碰），可作为"哪些是已裁决保留、哪些是本次拆除对象"的对照参照写法。

## Assumptions

- **累计口径 = 对 `progress[seq-1].phases` 现存 `duration_ms` 字段求和**，复用/对齐 `state.py::_total_duration_ms` 与 `spec_report.py::_total_duration_ms` 的既有逻辑，而非另起一套独立记账字段；差异只在于新增一个"运行中门禁"调用点（现有两处都是事后展示，不阻塞流程）。
- **累计范围只覆盖 run-progress 内的 phase**（implement / review-rN / fix-rN / archive），因为它们统一落在 `progress[seq-1].phases`；而 `spec_interrogate` / `spec_write` / `spec_fix-rN` / `spec_review-rN` 这几个 phase（用户诉求列出的 "spec_review-rN" 属于此列）**运行在 STATE_JSON.progress 之外**（`agent.py::_spec_timeout_state_path` 注释明确"spec 生成/评审流水线与 STATE_JSON.progress 解耦"，独立落在 `run_dir/spec-<change_id>/timeout_state.json`），累计墙钟若要覆盖 spec 侧 phase 需要**跨两个数据源**聚合，而不是只读 `progress[seq-1].phases` 一处——这是需要 design 显式论证的架构分叉点（见 Open Questions）。
- **跨 run 恢复**：`kapi init`（无 `--fresh`）复用同一个 `state.json`（同一 `run_ts`），`progress[seq-1].phases` 字典本身就是持久化的，因此"续算"在当前数据模型下是**默认发生的**（不需要额外持久化字段）；`--fresh` 会新建 `state.json`，累计值自然归零。假定这就是用户诉求"跨 run 恢复后是否续算"想要的语义（resume=续算，fresh=重算），design 需要显式确认并写清楚，而不是留白。
- **并行 change 各自计账**：由于 `progress[seq-1].phases` 本身按 `seq`（对应单个 change）分片，多个 change 并行跑（`parallel-layer-scheduling`）天然互不干扰——假定不需要额外的跨 change 隔离机制，只需在 design 里用一句话论证这一点，不需要新代码。
- **触发点位置**：假定累计墙钟检查应插入在"进入下一个 phase 之前"（类比 `agent.py::timeout_budget` 在 spawn 前查询的既有位置），即每次 3a/3b/3c 段准备调用 `kapi phase enter` / spawn agent 之前先查一次累计值；而不是每次 `_do_phase_exit` 之后被动检查（虽然功能等价，但前者更贴近现有 timeout-budget 的调用范式，且能在超限时更早地"不再启动下一个可能很长的 phase"）。
- **不新增 progress 状态值**：假定复用 `VALID_PROGRESS_STATUS` 已有的 `needs-user-decision`，只新增一个 auto-decide trigger（`budget-exhausted`）与对应的 reason 字符串，不修改 `state.py` 的状态枚举。
- **`categories_scanned` 字段本身保留，只拆监管链路**：假定用户诉求"拆除 category_recurrence 自报机制"specifically 指"复现判定 + `unsubstantiated` verdict + `category_recurrence_after_sweep_claim` telemetry"这条监管链路，而 `categories_scanned` 作为 fixer 自报的原始事实字段（RESULT 契约的一部分、lessons 前馈的输入）予以保留，因为它本身不是"监管"，只是记录；`category_streaks`（连续 streak 强制穷举）机制也保留，不在拆除范围。

## Open Questions

- 累计墙钟预算是否需要覆盖 spec 生成/评审侧的 4 个 phase（`spec_interrogate`/`spec_write`/`spec_fix-rN`/`spec_review-rN`）？这些 phase 的计时落在与 `STATE_JSON.progress` 完全解耦的独立文件（`run_dir/spec-<change_id>/timeout_state.json` 记的是 retries 不是 duration_ms，实际 duration 只以 telemetry `spec_review.round` 的 `duration_ms` 字段一次性 emit、未持久化累计值）。若要覆盖，需要新的持久化落点；若不覆盖，需在 design 与 spec 中显式声明为 Non-Goal 并说明理由（用户原始诉求的动机数据里 "spec_review 92.2h/37.4h" 已被单独列出，暗示可能是想覆盖，需要用户确认）。
- 8 小时默认预算超限后的收敛目标是"当前正在跑的这个 phase 允许跑完，下一个 phase 不再开始"，还是"一旦确认超限就应该立即中止当前正在执行的 phase"（例如通过 timeout 机制提前掐断一个正在运行中、预计会跑很久的 implement/fix）？如果是后者，需要与既有单次 agent timeout-budget 机制产生联动（例如把剩余累计预算作为本次 spawn 的 timeout 上限的额外约束项），这比"phase 之间的门禁"复杂得多，需要用户明确取舍。
- `--auto` 档下 budget-exhausted 复用 `skipped-auto` 语义（同 `agent-timeout-exhausted`）；交互档下用户诉求提到"同样 MUST 停，不得自动放行"，这是否意味着交互档也不再 `AskUserQuestion`、而是直接落 `needs-user-decision` 等人工介入（与 `--auto` 档表现一致，只是 auto 档额外经 `kapi auto-decide --apply` 自动落 `skipped-auto`，交互档停在 `needs-user-decision` 等人工在 Step 3d 处理）？需要用户确认两档在 budget-exhausted 上的行为差异边界。
- `budget-exhausted` 触发后是否应该像 `merge-evicted`/`archive-failed` 一样有专属的 `_decide` 分支保护（排除在跨 change 系统性阻塞检测 `_is_systemic_block` 之外），还是应该正常参与系统性检测（即连续 3 个 change 都因 budget-exhausted 被 skip，会触发全局 abort）？8 小时预算是一个**新的、可能高频触发的**软阈值，若不排除在系统性检测外，可能导致"每个大 change 都被判定 budget-exhausted → 3 个之后全局 abort"这种过度收敛，需要用户确认期望行为。
- 默认预算 8 小时是否需要项目级 TOML 可配置（`[coder]` 或新 section），配置项命名与既有 `coder.phase` 风格如何对齐？（类比 `coder-category-streak-sweep` 的阈值配置放在 `[coder]` 节且不新增 CLI 参数、不写入 `openspec/project.md` 的先例）
- `categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制被判定不在本次拆除范围——是否需要用户显式确认这一切割边界，还是本 change 应该把它们一并写入 proposal 的 Non-Goals 段以避免歧义？


## User Decisions (Interactive)

### D-1 — 不覆盖 spec 侧四个 phase

**裁决：累计预算只覆盖 implement / fix-rN / review-rN / archive，spec 侧（`spec_interrogate` / `spec_write` / `spec_fix-rN` / `spec_review-rN`）显式列为 Non-Goal。**

理由：近 14 天 1013 小时里 spec_review 仅 37.4 小时（3.7%），且 `spec_interrogate` / `spec_write` / `spec_fix` 连 top 榜都进不去；而长尾（109.7h / 109.6h / 92.7h 三个 change）全部来自 implement + fix。覆盖 spec 侧需要新建持久化落点（其计时目前只以 telemetry `spec_review.round` 的 `duration_ms` 一次性 emit、不落累计值，且与 `STATE_JSON.progress` 完全解耦），为 3.7% 的成本新增一套记账是不划算的范围扩张。

我在动机数据里列出 spec_review 是为了给出完整时间分布，**不是**暗示要覆盖它。proposal MUST 在 Non-Goals 写明此点与理由。

### D-2 — 收敛点是「phase 之间的门禁」，不掐断正在跑的 phase

**裁决：预算超限时，允许当前正在执行的 phase 跑完，但下一个 phase MUST NOT 开始。**

MUST NOT 与既有单次 agent `timeout-budget` 机制联动、MUST NOT 把剩余累计预算折算成本次 spawn 的 timeout 上限。理由：那样做需要在两个层级的预算之间建立耦合，复杂度远高于收益；而按不变量 3「笼子最小化」，能用最简单的确定性门达成目标就不该上复杂机制。

代价必须显式写清楚：最坏情况为「预算耗尽点 + 一个完整 phase」。以 implement p95 = 14303s（4 小时）计，8 小时预算的最坏墙钟约 12-13 小时。相对于现状 109.7 小时，这个近似度足够；design.md MUST 把该最坏值与「为什么接受」写成 Open Risk，MUST NOT 隐去。

### D-3 — 两档都停，只是落点不同

**裁决：`--auto` 与交互档在 budget-exhausted 上**行为一致：都停，都不自动继续、不自动 archive。

- `--auto` 档：经 `kapi auto-decide` 落 `skipped-auto`（复用 `agent-timeout-exhausted` 的既有语义）
- 交互档：直接落 `needs-user-decision` 等人工介入，**MUST NOT** 用 `AskUserQuestion` 询问"要不要再给点预算"然后自动续跑

理由：预算的意义就是强制人重新评估。若交互档能一路点"继续"，预算退化成一个提示框，长尾照跑不误。

### D-4 — budget-exhausted 排除在系统性阻塞检测之外

**裁决：`budget-exhausted` MUST 像 `merge-evicted` / `archive-failed` 一样有专属 `_decide` 分支，排除在 `_is_systemic_block` 的跨 change 统计之外。**

理由：预算耗尽是**设计内的软阈值命中**，不是故障信号。若参与系统性检测，连续 3 个大 change 命中预算就会触发全局 abort——把一个正常的"该请人看一眼了"升级成"整条流水线停摆"，是过度收敛。

### D-5 — 默认 8 小时，项目级 TOML 可配

**裁决：默认 8 小时；MUST 可通过项目级 TOML 配置；MUST NOT 新增 CLI 参数、MUST NOT 写入 `openspec/project.md`。**

命名与放置对齐 `coder-category-streak-sweep` 的既有先例（阈值配置进既有 section、不新增 CLI 面）。具体 section 与键名由 write 轮按仓库现有风格决定，但须在 design 记录选择理由。

配置值 MUST 经既有 `config.py` 的校验范式（类型 + 下界）校验，非法值 fail-closed 报 ConfigError，不静默回落默认值。

### D-6 — 拆除边界只到自报机制本身，其余显式列 Non-Goal

**裁决：本 change 只拆除 `category_recurrence_after_sweep_claim` 自报要求及其配套监管（含相关 prompt 契约与 telemetry 事件）。`categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制 MUST NOT 一并拆除，MUST 写入 proposal 的 Non-Goals 段以消除歧义。**

理由：拆前者有数据支撑（近 14 天触发 856 次、跨 6 周 1101 次，如此高的复发率证明"自报已清扫"这个信号本身不可信，监管它等于给噪音加码）；后两者**没有任何成本数据**，按不变量 3「硬轨应被真实方差打出来」，没被数据打中的就不动。
