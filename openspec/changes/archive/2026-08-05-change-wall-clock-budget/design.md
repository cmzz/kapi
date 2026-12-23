## Context

`kapi telemetry`（近 14 天：3114 事件 / 269 change / 1013 小时 phase 时间）显示中位数 change 健康（0.6h/4 轮），但前 3 个 change 吃掉 312 小时（31%），最长 109.7 小时只跑了 4 轮。成因是单 phase 墙钟失控（implement p50=2565s / p95=14303s），不是轮数。既有 `src/kapi/agent.py::timeout_budget()`/`record_timeout()`（base 1800s × 1.2^n、上限 3600s、最多 5 次超时后 exhausted）只管**单次 agent 调用**级别的重派预算，不管**跨 phase 累计**——一个 change 即使每次单独调用都在预算内、被反复重派 5 次，累计墙钟仍可能失控到 100+ 小时，且这个累计值在运行过程中对人不可见，只能靠 telemetry 事后聚合发现。

`progress[seq-1].phases` 字典已经是每个 change 每个已完成/进行中 phase 的 `duration_ms` 权威落点（`src/kapi/pipeline.py::_do_phase_enter`/`_do_phase_exit`）；对它求和的逻辑已经独立实现了两处（`state.py::_total_duration_ms` 供 state.md 渲染、`spec_report.py::_total_duration_ms` 供收尾报告），但两处都是**事后展示**，不是运行中的**门禁**。本 change 需要的是第三个用途：运行中、在决定是否进入下一个 phase 之前，读一次累计值并与预算比较——这是一个新的调用时机，不是又一次重新发明求和逻辑。

同一批数据里，`category_recurrence_after_sweep_claim`（fixer 自报某 category 已扫完、下一轮又复现的检测）近 14 天触发 856 次、跨 6 周 1101 次——复发率高到证明"自报已扫完"这个信号本身不可信，继续监管一个不可信信号只是给噪音加码，不产生真实防护价值，应当拆除。它与"连续 streak 强制穷举"（`category_streaks`）共享同一个 spec 文件（`openspec/specs/coder-category-streak-sweep/spec.md`）但是两套独立机制：前者判定"自报之后有没有复现"，后者判定"同一 category 连续出现几轮"——本 change 只拆前者。

## Goals / Non-Goals

**Goals：**

- 新增 per-change 累计墙钟预算查询命令 `kapi phase budget-check --seq N --phase <name>`，累计口径复用 `progress[seq-1].phases` 既有的 phase 记录求和；权威公式为 `duration_ms + prior_attempts_duration_ms`（round-4 spec-fix 更正，修复 F1：`prior_attempts_duration_ms` 是 D10 新增的滚存字段，用于承载同名 phase 被重新进入时更早尝试已产生的时长——见下）。MUST NOT 新建独立的计时存储/文件（不新增 state 之外的另一套持久化落点），但会在 `progress[seq-1].phases` 既有的 phase 记录结构上**扩展**两个新增字段（`attempt`、`prior_attempts_duration_ms`，D10），用于承载"同名 phase 被重新进入"这一既有场景下此前已丢失的时长贡献；这是对既有持久化契约的扩展，不是"零持久化变更"，Impact/Migration 已列出（修复 F1，与 proposal.md 保持一致口径）。
- 预算超限时：允许当前正在执行的 phase 跑完，下一个 phase MUST NOT 开始；`--auto` 档落 `skipped-auto`，交互档直接落 `needs-user-decision`（不经 `AskUserQuestion`）；两档均排除在跨 change 系统性阻塞检测之外。门禁覆盖**每一个** phase-start 事件（implement / review-r0 / 每轮 fix / 每轮 review / archive / force-archive 重试），不留空隙（见 D4，修复 F1）。
- 门禁查询本身失败时（state 不可读、`--seq` 越界、预算配置加载失败、返回体缺字段或字段类型非法、**应计且已结束 phase 的 `duration_ms` 缺失/非数值/为负**）MUST fail-closed：不得放行下一 phase，且落盘与"真实超限"可区分的原因，不得误报为预算超限（见 D9，修复 F2；round-2 spec-fix 补充 duration_ms 异常一类，修复 F3）。查询失败是基础设施性异常，MUST 正常参与跨 change 系统性阻塞检测（连续触发可整体中止），与"预算确已超限"MUST 排除在系统性检测外的既有约定互不冲突（见 D9，round-2 spec-fix 明确该差异不是矛盾）。
- 预算耗尽必须可观察：新增独立 telemetry 事件 + 复用 `auto_decide.decision` 事件；`state` 中可查（`progress[seq-1].reason` 携带 `budget-exhausted-*` 字符串；查询失败携带 `budget-check-query-failed-*` 字符串）。
- 默认 8 小时，`[coder]` 节 TOML 可配置，不新增 CLI 参数，不写入 `openspec/project.md`。
- 拆除 `category_recurrence_after_sweep_claim` 自报监管链路（复现检测计算、fix prompt 复现文案、review phase-exit 差集 emit、spec-report 的 `unsubstantiated` verdict），保留 `categories_scanned` 字段本身与 `category_streaks` 机制。

**Non-Goals：**（详见 proposal.md「Non-Goals」，此处不重复列出理由）

- 不覆盖 spec 侧四个 phase。
- 不掐断正在运行的 phase，不与单次 agent `timeout-budget` 机制耦合。
- 不新增 CLI 参数。
- 不调 `max_rounds`/`max_rounds_large`，不碰 `verify-tests-rerun`。
- 不一并拆除 `categories_scanned` 字段与 `category_streaks` 机制。

## 不变量 3 自问（MUST 显式论证）

> 加任何新硬轨前先问："**这是因为去掉人了吗？**" 不是，就别加。——`docs/principles.md` 不变量 3

**本次答案：不是。** kapi 仍然是人驾驭的 skill，人（编排者 + 用户）随时可以打断、查看 `kapi status`、手动 `Ctrl-C`。加这根硬轨的理由不是"要把 kapi 变成无人值守系统所以需要更多机器闸门"，而是一个更朴素的可观察性缺口：**今天没有任何机制在一个 change 跑到 109.7 小时时喊停，而人在长时运行（尤其是 `--auto` 档 fire-and-forget、或交互档但人没有全程盯屏）中也看不见这个累计值**——`kapi telemetry` 是事后聚合工具，要等到一次 run 彻底结束、或者人主动去跑它，才会暴露"这个 change 已经吃掉一整天"这件事；在 run 进行中，`state.md` 只逐 phase 展示、不做跨 phase 累计门禁判断，人没有一个"该收手了"的确定性信号。

这与不变量 3 的"笼子最小化"并不矛盾：本 change 不是给系统加一层新的自主决策能力（不判断"要不要继续"，只判断"是否该把决定权交还给人"），且严格通过 D-2 的裁决把复杂度压到最低——不联动既有 timeout-budget、不新建独立的计时存储/文件，只在既有数据落点（`progress[seq-1].phases`）上加一次运行中的读取+比较；D10 为了不丢失同名 phase 重复尝试的时长而在这一既有落点上扩展了两个新增字段（`attempt`/`prior_attempts_duration_ms`，round-4 spec-fix 更正表述，修复 F1），这仍是"只用一个既有数据源、不新建第二套账本"，与笼子最小化不矛盾——扩展既有结构的两个字段，比另建一套独立持久化机制复杂度低得多。这正是"用最简单的确定性门达成目标"的笼子最小化实践，而不是照搬 aidevos 式的重机器。

## Pattern Mapping

> 本段落原样带入 `pattern-interrogation.md` 的 `## Open Questions` 与 `## User Decisions (Interactive)`（该文件含 `## User Decisions (Interactive)` 标题，按契约取该分支）。

### Open Questions

- 累计墙钟预算是否需要覆盖 spec 生成/评审侧的 4 个 phase（`spec_interrogate`/`spec_write`/`spec_fix-rN`/`spec_review-rN`）？这些 phase 的计时落在与 `STATE_JSON.progress` 完全解耦的独立文件（`run_dir/spec-<change_id>/timeout_state.json` 记的是 retries 不是 duration_ms，实际 duration 只以 telemetry `spec_review.round` 的 `duration_ms` 字段一次性 emit、未持久化累计值）。若要覆盖，需要新的持久化落点；若不覆盖，需在 design 与 spec 中显式声明为 Non-Goal 并说明理由（用户原始诉求的动机数据里 "spec_review 92.2h/37.4h" 已被单独列出，暗示可能是想覆盖，需要用户确认）。
- 8 小时默认预算超限后的收敛目标是"当前正在跑的这个 phase 允许跑完，下一个 phase 不再开始"，还是"一旦确认超限就应该立即中止当前正在执行的 phase"（例如通过 timeout 机制提前掐断一个正在运行中、预计会跑很久的 implement/fix）？如果是后者，需要与既有单次 agent timeout-budget 机制产生联动（例如把剩余累计预算作为本次 spawn 的 timeout 上限的额外约束项），这比"phase 之间的门禁"复杂得多，需要用户明确取舍。
- `--auto` 档下 budget-exhausted 复用 `skipped-auto` 语义（同 `agent-timeout-exhausted`）；交互档下用户诉求提到"同样 MUST 停，不得自动放行"，这是否意味着交互档也不再 `AskUserQuestion`、而是直接落 `needs-user-decision` 等人工介入（与 `--auto` 档表现一致，只是 auto 档额外经 `kapi auto-decide --apply` 自动落 `skipped-auto`，交互档停在 `needs-user-decision` 等人工在 Step 3d 处理）？需要用户确认两档在 budget-exhausted 上的行为差异边界。
- `budget-exhausted` 触发后是否应该像 `merge-evicted`/`archive-failed` 一样有专属的 `_decide` 分支保护（排除在跨 change 系统性阻塞检测 `_is_systemic_block` 之外），还是应该正常参与系统性检测（即连续 3 个 change 都因 budget-exhausted 被 skip，会触发全局 abort）？8 小时预算是一个**新的、可能高频触发的**软阈值，若不排除在系统性检测外，可能导致"每个大 change 都被判定 budget-exhausted → 3 个之后全局 abort"这种过度收敛，需要用户确认期望行为。
- 默认预算 8 小时是否需要项目级 TOML 可配置（`[coder]` 或新 section），配置项命名与既有 `coder.phase` 风格如何对齐？（类比 `coder-category-streak-sweep` 的阈值配置放在 `[coder]` 节且不新增 CLI 参数、不写入 `openspec/project.md` 的先例）
- `categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制被判定不在本次拆除范围——是否需要用户显式确认这一切割边界，还是本 change 应该把它们一并写入 proposal 的 Non-Goals 段以避免歧义？

### User Decisions (Interactive)

#### D-1 — 不覆盖 spec 侧四个 phase

**裁决：累计预算只覆盖 implement / fix-rN / review-rN / archive，spec 侧（`spec_interrogate` / `spec_write` / `spec_fix-rN` / `spec_review-rN`）显式列为 Non-Goal。**

理由：近 14 天 1013 小时里 spec_review 仅 37.4 小时（3.7%），且 `spec_interrogate` / `spec_write` / `spec_fix` 连 top 榜都进不去；而长尾（109.7h / 109.6h / 92.7h 三个 change）全部来自 implement + fix。覆盖 spec 侧需要新建持久化落点（其计时目前只以 telemetry `spec_review.round` 的 `duration_ms` 一次性 emit、不落累计值，且与 `STATE_JSON.progress` 完全解耦），为 3.7% 的成本新增一套记账是不划算的范围扩张。

我在动机数据里列出 spec_review 是为了给出完整时间分布，**不是**暗示要覆盖它。proposal MUST 在 Non-Goals 写明此点与理由。

#### D-2 — 收敛点是「phase 之间的门禁」，不掐断正在跑的 phase

**裁决：预算超限时，允许当前正在执行的 phase 跑完，但下一个 phase MUST NOT 开始。**

MUST NOT 与既有单次 agent `timeout-budget` 机制联动、MUST NOT 把剩余累计预算折算成本次 spawn 的 timeout 上限。理由：那样做需要在两个层级的预算之间建立耦合，复杂度远高于收益；而按不变量 3「笼子最小化」，能用最简单的确定性门达成目标就不该上复杂机制。

代价必须显式写清楚：最坏情况为「预算耗尽点 + 一个完整 phase」。以 implement p95 = 14303s（4 小时）计，8 小时预算的最坏墙钟约 12-13 小时。相对于现状 109.7 小时，这个近似度足够；design.md MUST 把该最坏值与「为什么接受」写成 Open Risk，MUST NOT 隐去。

> **round-4 spec-fix 更正说明（修复 F5，不改写上方历史决策原文，仅附加更正）**：上文"以 p95 估算最坏 12-13 小时"的推导是编排者当时的错误——p95 是一个分位数，不是确定性上界，仍有约 5% 的 phase 比它更长，从 p95 不能推出任何"最坏情况"的确定性结论。本段保留原始交互记录用于追溯，但其"12-13 小时"数值**不再是本 change 的权威表述**；权威的最坏墙钟表述改为下方「Open Risk」一节，改用既有 `kapi agent timeout-budget` 机制的确定性参数（而非任何观测分位数）推导。

#### D-3 — 两档都停，只是落点不同

**裁决：`--auto` 与交互档在 budget-exhausted 上**行为一致：都停，都不自动继续、不自动 archive。

- `--auto` 档：经 `kapi auto-decide` 落 `skipped-auto`（复用 `agent-timeout-exhausted` 的既有语义）
- 交互档：直接落 `needs-user-decision` 等人工介入，**MUST NOT** 用 `AskUserQuestion` 询问"要不要再给点预算"然后自动续跑

理由：预算的意义就是强制人重新评估。若交互档能一路点"继续"，预算退化成一个提示框，长尾照跑不误。

#### D-4 — budget-exhausted 排除在系统性阻塞检测之外

**裁决：`budget-exhausted` MUST 像 `merge-evicted` / `archive-failed` 一样有专属 `_decide` 分支，排除在 `_is_systemic_block` 的跨 change 统计之外。**

理由：预算耗尽是**设计内的软阈值命中**，不是故障信号。若参与系统性检测，连续 3 个大 change 命中预算就会触发全局 abort——把一个正常的"该请人看一眼了"升级成"整条流水线停摆"，是过度收敛。

#### D-5 — 默认 8 小时，项目级 TOML 可配

**裁决：默认 8 小时；MUST 可通过项目级 TOML 配置；MUST NOT 新增 CLI 参数、MUST NOT 写入 `openspec/project.md`。**

命名与放置对齐 `coder-category-streak-sweep` 的既有先例（阈值配置进既有 section、不新增 CLI 面）。具体 section 与键名由 write 轮按仓库现有风格决定，但须在 design 记录选择理由。

配置值 MUST 经既有 `config.py` 的校验范式（类型 + 下界）校验，非法值 fail-closed 报 ConfigError，不静默回落默认值。

#### D-6 — 拆除边界只到自报机制本身，其余显式列 Non-Goal

**裁决：本 change 只拆除 `category_recurrence_after_sweep_claim` 自报要求及其配套监管（含相关 prompt 契约与 telemetry 事件）。`categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制 MUST NOT 一并拆除，MUST 写入 proposal 的 Non-Goals 段以消除歧义。**

理由：拆前者有数据支撑（近 14 天触发 856 次、跨 6 周 1101 次，如此高的复发率证明"自报已清扫"这个信号本身不可信，监管它等于给噪音加码）；后两者**没有任何成本数据**，按不变量 3「硬轨应被真实方差打出来」，没被数据打中的就不动。

### Analog 沿用/偏离说明

- **Analog A（`agent.py` 单次超时预算）**：沿用其"调用前查预算→超限则转 auto-decide 决策点，不再继续"的触发点形状与 caller 侧判空/异常处理模式（exit code + `.ok` + 字段类型校验，任一失败保守停止）；**偏离**在于本 change 是跨 phase 累计聚合，不是单次调用退避，二者不共享同一计数字段，也不互相调用（D-2）。
- **Analog B/C（phase 计时落点 + 两处既有求和实现）**：直接复用 `progress[seq-1].phases` 作为唯一数据源，不新增记账写入点；求和逻辑对齐既有实现但作为**第三个消费方**新增一次调用（运行中门禁），不是第三次重新发明同一段代码（见 Decision D2）。
- **Analog D（auto-decide 触发器范式）**：`budget-exhausted` 分支形态直接照抄 `merge-evicted`（前置于系统性检测、终态 skip、不重试）而非 `agent-timeout-exhausted`（后者仍在系统性检测范围内）——因为 D-4 明确要求排除在系统性检测外，`merge-evicted` 的代码位置（系统性检测判断**之前**直接 return）恰好是这个语义的现成实现范式。
- **Analog E（needs-user-decision 收敛范式）**：交互档直接复用 `progress[seq-1].status = "needs-user-decision"` 这一既有状态值与既有"检查到 needs-user-decision 立即进 3d、不继续"控制流分叉，不新增状态值，只新增 reason 字符串前缀 `budget-exhausted-`。
- **Analog F（待拆除机制的精确边界）**：`category_streaks`（含其共享的 `_review_rounds_ordered` 辅助函数）与 `categories_scanned` 字段本身完全保留；只拆 `recurred_categories`/`recurred_category_names`/`_fix_scanned_ordered`/`_parse_scanned_csv` 及其全部消费链路（见 Decision D8）。

## Decisions

### D1 — 配置：`[coder].wall_clock_budget_hours`，默认 8.0，`CoderConfig` 新字段

对齐 `CoderConfig.category_streak_threshold`（同样是 `[coder]` 顶层键、无 CLI 覆盖、`__post_init__` 校验非法值 fail-closed）的既有先例：

```python
# CoderConfig（src/kapi/config.py）新增字段
wall_clock_budget_hours: float = 8.0

# __post_init__ 新增校验（同 category_streak_threshold 校验范式）：
if (
    not isinstance(self.wall_clock_budget_hours, (int, float))
    or isinstance(self.wall_clock_budget_hours, bool)
    or self.wall_clock_budget_hours <= 0
):
    raise ConfigError(
        f"[coder].wall_clock_budget_hours 必须是正数，得到："
        f"{self.wall_clock_budget_hours!r}"
    )
```

TOML 加载函数（`load_config` 内 `coder_raw` 解析块）新增 `wall_clock_budget_hours_raw = coder_raw.get("wall_clock_budget_hours", 8.0)`，同一 dataclass 校验入口生效，不单独重复校验逻辑。

取小时而非毫秒作为配置单位：与用户诉求原文"默认 8 小时"直接对应，避免配置文件里出现一个不直观的毫秒大数；换算到 `budget_ms = int(wall_clock_budget_hours * 3600 * 1000)` 只在查询命令内部发生一次。

备选：新增独立 `[budget]` 顶层 section。放弃，因为 D-5 明确要求对齐 `coder-category-streak-sweep` 的既有先例（阈值配置进 `[coder]` 既有 section），且预算概念本质上是"coder 执行多久算过量"，与 `category_streak_threshold` 同属"coder 该收敛了"这一类阈值，归入同一 section 认知负担更低。

### D2 — 累计口径：复用 `state.py::_total_duration_ms`，提升为公开 `total_duration_ms`

`state.py::_total_duration_ms(phases)`（204-212 行）与 `spec_report.py::_total_duration_ms(entry)`（93-102 行）逻辑逐字同构，均已是"对某 change 的 phases 求和"的既有实现（Analog C）。本 change 新增的 budget-check 是第三个消费方，**不第三次重新实现**同一段代码：

- `state.py::_total_duration_ms` 去掉前导下划线、提升为模块公开 API `total_duration_ms(phases: dict) -> int | None`（签名与行为完全不变，仅可见性变化）；`state.py` 内部唯一调用点（282 行，`render_state_md`）同步改名。
- 新增的 budget-check 逻辑（见 D3）从 `state` 模块 import 并调用 `_state.total_duration_ms(phases)`——但**仅在 budget-check 自身完成范围过滤与合法性校验之后**（round-2 spec-fix 新增前置步骤，修复 F3）：`total_duration_ms` 本身不做四类 phase 范围过滤，也不校验负数（只对非 `None` 的 `duration_ms` 做 `int(d)` 求和，`d` 为非法字符串时会抛异常向上传播、天然 fail-closed；但 `d` 为负数时会被正常累加，不会被拒绝），这是它服务 `state.md` 展示场景时的既有、合理行为（展示一个可能异常的负值好过直接崩渲染）。budget-check 场景语义不同——负值或范围外 key 若被静默接受，会低估累计值、可能错误放行超限 change，属于安全门，因此 budget-check MUST NOT 直接把 `total_duration_ms` 的宽松产出当作最终判定输入，MUST 先做 D3 描述的范围过滤 + 合法性校验，再把过滤后的 phases 子集传给 `total_duration_ms` 求和。
- `state.py::total_duration_ms` 函数本身**不改**（不新增范围过滤或负数校验形参，保持 `state.md` 展示场景的既有宽松行为不变）——避免为了 budget-check 一个消费方的更严格需求而改变一个被 `state.md` 渲染路径依赖的既有函数的宽松语义，那是与本 change 目标无关的行为变更，出了范围就不做；严格校验完全封装在 budget-check 自身的调用前置逻辑里（D3）。
- `spec_report.py::_total_duration_ms` **保持不变，不做去重重构**——它服务的是收尾报告场景（事后展示），与运行中门禁是不同调用时机、不同调用方，本 change 的范围纪律（"MUST 保持小"）不要求顺手重构一个已经在正常工作、只是巧合同构的既有函数；把它也改成从 `state` 模块 import 属于与本 change 目标无关的清理性重构，出了范围就不做。

### D3 — 新增查询命令 `kapi phase budget-check --seq N --phase <name>`

放在 `src/kapi/events.py`（与 `phase enter`/`phase exit` 同源模块，复用其 `VALID_PHASE_RE`/`_validate_phase` 校验 `--phase` 取值为 `implement|archive|review-rN|fix-rN` 之一——这一约束天然把 D-1 的"只覆盖这四类 phase"编码进类型系统，spec 侧 phase 名字不满足该正则，传入即报错，不会被误用去查询 spec 侧累计值）：

```python
# round-2 spec-fix：新增范围过滤 + 合法性校验，修复 F3（去掉原 `or 0` 的静默低估路径）
_IN_SCOPE_PHASE_RE = VALID_PHASE_RE  # 复用 D3 既有引用的同一份正则，implement|archive|review-r\d+|fix-r\d+


class BudgetCheckDataError(Exception):
    """应计且已结束 phase 的 duration_ms 缺失/非法/为负——与 ConfigError/state_not_found/
    seq_out_of_range 同属 D9 fail-closed 校验覆盖的异常类，未被单独 catch，正常向上传播、
    exit code 非 0，调用方（kapi-run.md，D4/D9）据此判定为查询失败。"""


def _scoped_valid_phases(phases: dict) -> dict:
    """按 D1 范围过滤（只保留四类 phase 键，其余静默丢弃，不报错，修复 F3 的"范围外
    key 不计入"要求）；对保留下来的每个已结束 phase 校验 duration_ms 合法性（非 None
    则必须是非 bool 的 int/float 且 >= 0，否则 fail-closed 抛错，修复 F3 的"负数/非
    数值不得被当 0 吞掉"要求）。"""
    scoped = {k: v for k, v in phases.items() if _IN_SCOPE_PHASE_RE.match(k)}
    for k, v in scoped.items():
        entry = v or {}
        d = entry.get("duration_ms")
        status_done = entry.get("status") == "done"
        if d is None:
            if status_done:
                raise BudgetCheckDataError(
                    f"phase {k!r} 已标记完成但缺少 duration_ms"
                )
            continue  # 未完成 phase 允许没有 duration_ms（正常在途状态）
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d < 0:
            raise BudgetCheckDataError(
                f"phase {k!r} 的 duration_ms 非法：{d!r}"
            )
    return scoped


def budget_check(args: argparse.Namespace) -> None:
    """``kapi phase budget-check --seq N --phase <name>``。

    纯查询；不修改 state。累计口径 = progress[seq-1].phases 中范围内四类 phase 现存
    duration_ms 求和（先经 `_scoped_valid_phases` 过滤+校验，再复用 state.total_duration_ms
    对已验证子集求和，design D2/D3）。--phase 仅用于携带"即将进入哪个 phase"这一上下文
    信息（写入 reason 字符串与 telemetry 事件），不参与累计值计算本身——累计值恒为该
    change 迄今为止全部已落盘、范围内、已验证 phase 的总和，与即将进入哪个 phase 无关。
    """
    _validate_phase(args.phase)
    p = _paths.load_paths(args)
    state = _state.read_state(p.state_json)
    entry = state["progress"][args.seq - 1]
    phases = entry.get("phases") or {}
    scoped = _scoped_valid_phases(phases)  # 未捕获异常向上传播 → fail-closed（D9）
    # 校验通过后，scoped 内全部 duration_ms 均合法；total_duration_ms 返回 None 仅代表
    # "范围内暂无任何已结束 phase"（例如 implement 尚未开始时的首次查询），是合法初始态，
    # 不是异常，此处折算为 0 不构成 F3 指出的"静默低估"（低估需要先有一个非法/缺失值被
    # 吞掉，而这里根本不存在任何范围内条目）。
    cumulative_ms = _state.total_duration_ms(scoped) or 0
    cfg = load_config(p.repo_root)
    budget_ms = int(cfg.coder.wall_clock_budget_hours * 3600 * 1000)
    exceeded = cumulative_ms >= budget_ms
    if exceeded:
        _telemetry.emit_budget_exceeded(
            proj_key=p.proj_key, canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts, change_seq=args.seq, change_id=entry["change_id"],
            phase=args.phase, cumulative_ms=cumulative_ms, budget_ms=budget_ms,
            budget_hours=cfg.coder.wall_clock_budget_hours,
            checkpoint="phase-start-gate",  # round-3 spec-fix 新增，修复 F2；见 D11
        )
    _io.emit({
        "ok": True, "seq": args.seq, "change": entry["change_id"], "phase": args.phase,
        "cumulative_ms": cumulative_ms, "budget_ms": budget_ms,
        "budget_hours": cfg.coder.wall_clock_budget_hours, "exceeded": exceeded,
    })
```

CLI 注册（`cli.py` `phase` 子命令组新增 `budget-check` 子解析器，`--seq`/`--phase` 均必填），错误处理（`state_not_found`/`seq_out_of_range`/`env_missing`）复用既有 `_paths.load_paths`/`_state.read_state` 抛错约定，与 `agent.py::timeout_budget` 同构（Analog A）。

> **round-3 spec-fix 补充说明（修复 F1）**：上方 `_scoped_valid_phases` 示例代码只做范围过滤 + 单记录合法性校验，尚未处理"同名 phase 被多次进入、旧记录被覆盖"的场景（F1 指出的持久化契约缺口）。D10 在此基础上补充了 `prior_attempts_duration_ms` 滚存字段与对应的合并求和逻辑，**D10 的 `_scoped_valid_phases` 版本取代本节示例代码**，`budget_check()` 函数体其余部分（config 加载、`exceeded` 判定、telemetry emit、返回体）不变，仅其内部调用的 `_scoped_valid_phases` 与随后一行 `cumulative_ms = _state.total_duration_ms(scoped) or 0` 的输入语义按 D10 更新（`scoped` 现直接是已合并贡献值的字典，无需改动这一行本身）。

**telemetry 只在 `exceeded=True` 时发**（不是每次查询都发）：与 `verify-tests-rerun` 笼子"成本≈0，仅真失败时 fire"的既有原则一致（`cage-retention-policy` 已确立的模式），避免每个 phase 边界都产生一条"未超限"噪音事件。

### D4 — 调用现场：kapi-run.md 6 处插入点，覆盖每一个 phase-start 事件（修复 F1，不留空隙）

> **F1 修复说明**：上一轮 spec-fix 前的版本只在 4 处插入（3a/3b 段首/循环体顶部/3c 段首），刻意跳过"循环体内 fix-rN 之后的 review-rN"与"3d force-archive 重试"两处，理由是"同一段顺序执行、无用户可感知决策点"。语义评审指出这与 spec Requirement 的原文（"下一个尚未开始的 phase MUST NOT 被启动"，未限定粒度）矛盾：预算在 fix-rN 执行期间跨线后，紧随其后的 review-rN、以及 3d 触发的 force-archive 仍会无条件启动，最坏墙钟因此不是设计宣称的"预算耗尽点 + 一个完整 phase"，而可能是"+ 两个完整 phase"（fix 完整跑完 + review 完整跑完，甚至再加一次 force-archive）。本轮采纳 Recommendation 的第一个选项：**收紧实现以匹配已有的 spec 契约**，而不是放宽 spec 契约去迁就实现——因为前者代价更小（多两个调用点，无需改 proposal/spec/重新量化）、且真正兑现了 D-2 裁决原本承诺的近似度。

在 `plugins/kapi/commands/kapi-run.md`，`kapi phase budget-check` 在以下 **6 处**"即将启动一个尚未开始的 phase"之前调用，逐一覆盖 tasks.md 任务 0 确定性枚举出的全部 phase-start 调用点（无遗漏、无跳过）：

1. **3a 段首**（`IMPL=$(kapi implement run --seq $SEQ)` 之前，行 243）：查一次预算。首次进入 implement 时 `cumulative_ms` 恒为 0（implement 是首个 phase），此处检查主要是保持"每个 phase 边界都过一次门"的结构一致性，非首要防护点。
2. **3b 段首、进入 review-r0 之前**（`R=$(kapi review run --seq $SEQ --round 0)` 之前，行 331）：implement 刚完成，第一个有意义的检查点。
3. **3b 循环体顶部、每次 `kapi fix run --seq $SEQ --round $N` 之前**（行 355）：长尾场景的主要拦截点之一——fix-rN 与 review-r(N-1) 反复交替正是墙钟失控的主要来源。
4. **3b 循环体内、`kapi fix run` 之后紧随的 `kapi review run --seq $SEQ --round $N` 之前**（行 439，本轮新增）：fix-rN 刚跑完，若预算在 fix-rN 执行期间被跨过，此处拦下紧随的 review-rN，不再无条件放行。
5. **3c 段首**（`ARCH=$(kapi archive run --seq $SEQ)` 之前，行 462）：review-fix 循环刚判定 blocking==0，archive 前最后一道门。
6. **3d 决策点、force-archive 分支内的 `kapi archive run --seq $SEQ` 之前**（行 502，本轮新增）：无论此次 force-archive 是 3d 首次触发（经 stale/max-rounds 到达，此前从未跑过 archive）还是 archive-failed 后的二次重试，都是"启动一个尚未开始/尚未成功完成的 archive phase 尝试"，与 3c 段首同性质，同样需要门禁。

不再存在"某个 phase-start 调用点故意不检查"的粒度取舍——6 处覆盖 tasks.md 任务 0 枚举出的**全部** `kapi implement/review/fix/archive run` 调用点（含循环体内后续 review 与 force-archive 二次调用），设计不再宣称任何"跳过"，D-2 承诺的"预算耗尽点 + 一个完整 phase"最坏墙钟因此成立（见 Open Risk 一节，已同步更新）。

调用返回后的分支逻辑（先做 D9 的 fail-closed 校验，再判断 `.exceeded`）：

```bash
BC=$(kapi phase budget-check --seq $SEQ --phase <即将进入的 phase 名>)
BC_EXIT=$?
# 先做 fail-closed 校验（D9，修复 F2）：exit code、.ok、.exceeded 类型任一不满足 → 查询失败，
# 与"真实超限"分支互斥，不得混淆（不得因取不到 .exceeded 而误判为 false 从而放行）。
if [ $BC_EXIT -ne 0 ] \
   || [ "$(printf '%s' "$BC" | jq -r '.ok // false')" != "true" ] \
   || ! printf '%s' "$BC" | jq -e '.exceeded | type == "boolean"' >/dev/null 2>&1; then
  if [ -n "$AUTO" ]; then
    DEC=$(kapi auto-decide --trigger budget-check-failed --seq $SEQ --apply)
    ACTION=$(printf '%s' "$DEC" | jq -r '.action')   # 通常 skip；连续触发可能被系统性检测判定 abort
  else
    # 交互档：MUST NOT AskUserQuestion（查询本身失败，没有可靠信息支撑向用户提问）
    kapi state set-progress --seq $SEQ --status needs-user-decision \
      --reason "budget-check-query-failed-<即将进入的 phase 名>"
  fi
  { 跳过该 change 剩余 phase，进入下一个 change（不是整个 run abort，除非系统性检测触发）; }
elif [ "$(printf '%s' "$BC" | jq -r '.exceeded')" = "true" ]; then
  if [ -n "$AUTO" ]; then
    DEC=$(kapi auto-decide --trigger budget-exhausted --seq $SEQ --apply)
    ACTION=$(printf '%s' "$DEC" | jq -r '.action')   # 恒为 skip（D-4：无 continue-retry 分支）
    # 按 skip 语义：继续下一个 change
  else
    # 交互档：MUST NOT AskUserQuestion；直接落 needs-user-decision，打印局面后继续下一个 change
    kapi state set-progress --seq $SEQ --status needs-user-decision \
      --reason "budget-exhausted-$(printf '%s' "$BC" | jq -r '.phase')"
  fi
  { 跳过该 change 剩余 phase，进入下一个 change（不是整个 run abort）; }
fi
```

3d 决策表新增两行：

| 触发场景 | `--trigger` 值 |
|---|---|
| 累计墙钟预算超限（下一 phase 前） | `budget-exhausted` |
| 累计墙钟预算门禁查询失败（下一 phase 前） | `budget-check-failed` |

并在 3d 小节紧邻该表处新增说明："`budget-exhausted` 与 `budget-check-failed` 是**唯二**不遵循标准 3d 双档分叉（auto 走 `kapi auto-decide`、交互走 `AskUserQuestion`）的触发场景——交互档 MUST NOT 用 `AskUserQuestion` 询问是否续跑或是否忽略查询失败继续，两者均直接落 `needs-user-decision`（前者 D-3，后者 D9）。二者 reason 字符串前缀严格区分（`budget-exhausted-*` vs `budget-check-query-failed-*`），不得混用，以满足'查询失败不得误报为预算超限'（F2）。"

### D5 — auto-decide：新增 `budget-exhausted` trigger，前置分支排除系统性检测

`VALID_TRIGGERS` 新增 `"budget-exhausted"`。`_decide()` 新增分支，位置与形态直接照抄 `merge-evicted` 分支（在系统性阻塞检测判断**之前** `return`，天然满足 D-4 的排除要求，不需要额外的排除条件列表）：

```python
if trigger == "budget-exhausted":
    out.update({
        "action": "skip",
        "reason": "wall-clock-budget-exhausted",
        "set_status": "skipped-auto",
        "skipped_reason": "budget-exhausted",
    })
    return out
```

不给 `continue-retry` 机会（同 `agent-timeout-exhausted` 分支的既有形态，Analog D 已指出）：累计预算耗尽后"再试一次"没有意义，因为累计值不会因重试而下降，只会继续增长。

`auto-decide-trigger-contract` capability 的既有 Requirement（"skill 侧 trigger 词表与代码词表一致"）是通用性断言，不枚举具体 trigger 名，`budget-exhausted` 天然落入其覆盖范围，**不需要修订该 spec**——只需要保证 `tests/test_auto_decide_trigger_contract.py` 的静态扫描能在 kapi-run.md 与 `VALID_TRIGGERS` 中同时找到该新值（两处任一遗漏，既有守卫测试会 fail）。

### D6 — 可观察性：新增 `phase.budget_exceeded` telemetry 事件 + 两条 `_CAGE_DEFS` 登记

`telemetry.py::EMIT_FIELD_CONTRACT` 新增：

```python
"phase.budget_exceeded": frozenset({
    "proj_key", "canonical_proj_key", "run_ts", "change_seq", "change_id",
    "phase", "cumulative_ms", "budget_ms", "budget_hours",
    "checkpoint",  # round-3 spec-fix 新增，修复 F2：取值 "phase-start-gate" |
                   # "phase-exit-settlement"，见 D11——区分该条超限记录来自门禁拦截
                   # 还是纯观测的结算检查，不得混为一谈。
}),
```

新增 `emit_budget_exceeded(...)`（签名对应上表字段），由 D3 的 `budget_check()` 在 `exceeded=True` 时调用——这一事件独立于后续走 auto/interactive 哪条路径，检测到超限即发，覆盖"耗尽必须可观察"的用户诉求在两档下的统一入口。

`_CAGE_DEFS` 新增三条：

```python
{"name": "budget-exhausted", "kind": "auto_decide.decision", "trigger": "budget-exhausted", "has_data": True},
{"name": "wall-clock-budget-exceeded", "kind": "phase.budget_exceeded", "trigger": None, "has_data": True},
{"name": "budget-check-failed", "kind": "auto_decide.decision", "trigger": "budget-check-failed", "has_data": True},
```

前两条对齐既有 `agent-timeout-exhausted` 等 `auto_decide.decision` 系列笼子的登记形态（Analog D），前者只在 `--auto` 档触发时计数；后者独立统计"检测到超限"这一事实本身，不受运行档位影响。第三条（D9，修复 F2）单独统计"auto 档因门禁查询失败而 skip 了几次"——与 `budget-exhausted` 分属不同 `_CAGE_DEFS` 条目，避免"查询失败"被误计入"真实超限"的统计口径。第四条（`budget-settlement-check-failed`，D13，round-4 spec-fix 新增，修复 F8）单独统计"结算观测自身失败了几次"——与前三条均不同：它既不是"预算超限"也不是"门禁查询失败"，而是"纯观测检查本身出了问题"这一独立的基础设施健康度信号。四个笼子分别回答四个不同问题："auto 档因预算被 skip 了几次"、"这个仓库到底有多少次真正撞到过预算上限"、"auto 档因门禁查询本身失败而 skip 了几次（基础设施健康度信号）"、"结算观测本身失败了几次（同为基础设施健康度信号，但不影响任何 phase 的推进）"。

state 侧可查性：交互档的 `needs-user-decision` 状态与 `reason="budget-exhausted-<phase>"` 直接落在 `progress[seq-1]`（既有字段，`kapi state get`/`state.md` 可查，Analog E）；auto 档的 `skipped-auto` 状态与 `skipped_reason="budget-exhausted"` 同理。两档均不需要新增 state 字段。

### D7 — 交互档收敛：`needs-user-decision` 直落，跳过 `AskUserQuestion`

`budget-exhausted` 是 3d 决策表中唯一在交互档下也不经 `AskUserQuestion` 的场景（D-3）。实现上，kapi-run.md 的 budget-check 分支（D4）在 `AUTO` 未设置时直接调用既有 `kapi state set-progress --seq $SEQ --status needs-user-decision --reason ...`（Analog E 已确认该 CLI 与状态值均无需变更），不进入标准 3d 小节的 `AskUserQuestion` 分叉；该 change 随后被跳过（continue 下一个 change），run 本身不中断、不 abort。这与"两档都停"（D-3）不矛盾：停的是**这一个 change 的自动推进**，不是整条 run。

### D8 — 拆除 `category_recurrence_after_sweep_claim`：精确文件级删除清单

按 Analog F 的消费点枚举，逐一确认删除范围（`category_streaks`/`categories_scanned` 及其共享辅助函数完全不动）：

| 文件 | 删除对象 | 保留对象 |
|---|---|---|
| `src/kapi/trend.py` | `recurred_categories()`（98-121 行）、`recurred_category_names()`（124-126 行）、`_fix_scanned_ordered()`（59-71 行，仅被前者调用）、`_parse_scanned_csv()`（33-44 行，仅被前者调用） | `category_streaks()`（75-93 行）、`_review_rounds_ordered()`（46-57 行，被 `category_streaks` 与被删函数共用，`category_streaks` 仍需要它） |
| `src/kapi/coder.py` | ~433-434/454-455 行：`recurred = _trend.recurred_category_names(phases)` 与 `recurred_categories=recurred` 关键字参数 | `streaks = _trend.category_streaks(phases)` 与 `category_streaks=streaks` 不变 |
| `src/kapi/agent.py` | ~244/258 行：同上（`_render_prompt_file` 的第二个独立调用点，Analog F 未列出但确定性搜索命令会枚举出） | 同上 |
| `src/kapi/templates.py` | `render_fixer()` 的 `recurred_categories` 形参；`_render_escalation_section()` 的 `recurred` 形参与"复现/未被证实"文案分支；`escalated` 计算式中 `\| set(recurred)` 部分 | `_render_escalation_section()` 保留（形参精简为 `escalated, streaks, threshold`），`escalated = {c for c, n in streaks.items() if n >= threshold}`（纯 streak 判定） |
| `src/kapi/pipeline.py` | `_do_review_phase_exit_and_trend()` 内 `recurred_before`/`recurred_after`/`captured["new_recurrences"]` 计算与其后的 `_telemetry.emit_category_recurrence(...)` 循环（约 427-483 行区间） | 函数其余逻辑（`duration_ms`/`blocking_trend`/`categories_seen`/events.jsonl 追加）不变 |
| `src/kapi/telemetry.py` | `emit_category_recurrence()`（约 1153-1181 行）；`EMIT_FIELD_CONTRACT["category_recurrence_after_sweep_claim"]`（137-140 行） | `_CAGE_DEFS` 本就未登记该 kind（无需删除任何 cage 条目） |
| `src/kapi/spec_report.py` | `_verify_categories_scanned()` 内 `recurred = _trend.recurred_categories(...)` 与 `if recurred: base["verdict"]="unsubstantiated"; base["recurred"]=recurred` 分支（226-269 行区间）；`_aggregate_self_report_verdict()` 内 `if "unsubstantiated" in verdicts: return "unsubstantiated"` 分支（271-278 行区间）；markdown 渲染中 `for rec in cs.get("recurred") or []:` 循环（约 494 行） | 函数其余逻辑（`categories_seen`/`categories_scanned`/`missing` 三态 ok/warn/unverifiable 判定）不变；`unsubstantiated` 移除后 `_aggregate_self_report_verdict` 汇总优先级退化为 `warn > unverifiable > ok`（因为 `unsubstantiated` 是该 verdict 唯一来源，确认删除后不会再有任何路径产生它，见下方求证） |

**求证 `unsubstantiated` 是复现判定唯一来源**：`_verify_regressions()`（162-199 行）只产生 `ok`/`warn`/`unverifiable` 三种 verdict，从未产生 `unsubstantiated`；`_verify_categories_scanned()` 在移除复现分支后同理只剩三态。因此删除后 `_aggregate_self_report_verdict()` 的 `"unsubstantiated" in verdicts` 分支必然恒假，整段連带删除不遗留死代码，也不改变 `spec.report` 事件的 `self_report_summary_verdict` 字段契约（字段仍存在，只是取值集合收窄）。

`plugins/kapi/agents/kapi-coder.md` 与 `plugins/kapi/hooks/verify-subagent-result.sh` 均不引用 `unsubstantiated`/`复现`/`recurred`（已用 `rg` 确认零匹配），**不需要改动**——`categories_scanned=<list>` 的 RESULT 契约文案原样保留（D-6）。

### D9 — 门禁查询失败：fail-closed，新增 `budget-check-failed` trigger（修复 F2；round-2 spec-fix 补充 F3）

`kapi phase budget-check` 本身可能失败：state 文件不可读/不存在（`state_not_found`）、`--seq` 越界（`seq_out_of_range`）、`[coder].wall_clock_budget_hours` 配置非法（`ConfigError`，加载即报错，见 D1）、返回体缺少 `.exceeded` 字段/字段类型非布尔（防御性场景）、**或应计且已结束 phase 的 `duration_ms` 缺失/非数值/为负（`BudgetCheckDataError`，见 D3 `_scoped_valid_phases`，round-2 spec-fix 新增，修复 F3）**。这些均是"无法确定是否超限"的失败，MUST NOT 被当作"未超限"处理——D3 原示例代码（`if .exceeded == true`）在查询失败时 `jq -r '.exceeded'` 取到 `null`/空串，字符串比较 `!= "true"` 恒真，从而静默放行下一 phase；这正是语义评审 F2 指出的 fail-open 缺口：核心安全门存在两种合理实现（fail-open / fail-closed），未被 spec 收敛。F3 指出的是同一缺口的另一面：D3 原示例代码对累计值求和用 `total_duration_ms(phases) or 0`，若某已结束 phase 的 `duration_ms` 缺失/非法，`total_duration_ms` 对非法字符串会抛异常（天然 fail-closed），但对负数不做任何拒绝、正常累加——负数会拉低 `cumulative_ms`，可能把一个本该超限的 change 误判为未超限而放行，这与"门禁查询失败"是同一类"数据不可信、不得静默通过"问题，round-2 spec-fix 已在 D3 `_scoped_valid_phases` 中统一堵上（负数与非法类型均在求和前抛 `BudgetCheckDataError`）。

**round-2 spec-fix 澄清（消解 F2 指出的 spec 矛盾）**：本节"查询失败MUST正常参与系统性检测"与 spec 中「预算耗尽不计入跨 change 系统性阻塞判定」Requirement 描述的是**两类不同触发**的不同行为，不是矛盾——前者（`budget-check-failed`）代表基础设施本身不可信（state 损坏、配置非法、累计数据本身异常），MUST 被允许在连续触发时升级为整体中止，理由是"基础设施故障不得被静默吞掉"（编排者裁决，round-2）；后者（`budget-exhausted`）是设计内软阈值命中，继续保持排除。spec.md 的「门禁查询失败时 fail-closed，不得放行」Requirement 与「预算耗尽不计入跨 change 系统性阻塞判定」Requirement 均已在 round-2 spec-fix 中显式补充这一区分（互相 cross-reference），不再存在对同一输入给出两种可能终态的歧义。

修复：调用方（kapi-run.md，D4）在读 `.exceeded` 之前，先做与既有 `agent timeout-budget` 调用同构的三层校验（Analog A 已确立的范式，3a 段既有代码：exit code 为 0、`.ok == true`、目标字段类型合法）。三者任一不满足即判定为"门禁查询失败"，与 `.exceeded == true`（真实超限）走互斥分支：

- **`--auto` 档**：`kapi auto-decide --trigger budget-check-failed --seq $SEQ --apply`。`VALID_TRIGGERS` 新增 `"budget-check-failed"`：`action=skip, reason="budget-check-query-failed", set_status="skipped-auto", skipped_reason="budget-check-failed"`。**不**放入 `RETRY_TRIGGERS`（查询失败没有"同一 phase 内重试"语义——下次运行到同一插入点会重新查询，天然等价于重试，不需要额外计数字段）。**不**比照 `merge-evicted`/`archive-failed`/`budget-exhausted` 排除在 `_is_systemic_block` 之外——查询失败是基础设施性异常（state 损坏、配置错误），不是设计内软阈值命中，若连续 3 次触发理应被系统性检测判定为 `abort`，与 `implementer-failed` 等真实失败 trigger 同等对待（不新增排除条件，直接沿用 `_decide()` 默认路径）。
- **交互档**：直接 `kapi state set-progress --seq $SEQ --status needs-user-decision --reason "budget-check-query-failed-<phase>"`，MUST NOT `AskUserQuestion`（与 D-7 的 budget-exhausted 分支同构：查询本身已经失败，没有可靠信息支撑向用户提出"继续与否"的问题，唯一安全动作是停）。

两档共同点：该 change 剩余 phase 均不再推进，进入下一个 change（不是整个 run abort，除非触发系统性检测）。

**reason 字符串前缀严格区分**（`budget-check-query-failed-*` vs `budget-exhausted-*`），满足 F2"落盘可识别原因、不得误报预算超限"的要求：`kapi state get`/`state.md`/telemetry 消费方均可确定性区分"真实超限"与"查询失败"两类事件，不会把一次基础设施异常误统计进 `wall-clock-budget-exceeded` 笼子（D6）。

`auto-decide-trigger-contract` capability 的既有 Requirement（"skill 侧 trigger 词表与代码词表一致"）同 D5，天然覆盖新增的 `budget-check-failed`，不需要修订该 spec，只需保证静态扫描测试在 kapi-run.md 与 `VALID_TRIGGERS` 中同时找到该新值。

### D10 — 持久化契约扩展：phase attempt 累计（修复 F1，round-3 spec-fix 新增）

**问题**：`_do_phase_enter`（`pipeline.py:211`）以 phase 名为 key 整体覆写 `entry["phases"][phase] = {...}`——同名 phase 被重新进入（implement 超时重派 3a、fix-rN 同轮次失败重试、archive 失败后经决策点 force-archive 二次尝试，均在 kapi-run.md 中"回到对应阶段重试"）时，上一次已结束尝试的 `duration_ms` 被直接覆盖丢失。D3 的累计口径只读 `progress[seq-1].phases` 现存快照，一旦某 phase 名累计被重新进入 ≥2 次，更早尝试的时长即从累计值中永久消失——这正是 F1 指出的"反复重派耗时漏算"缺口，且与本 change 的原始动机数据（implement p95=14303s、既有 timeout-budget 允许最多 5 次超时重派）直接相关：长尾场景恰恰是重试最频繁的场景。

**修复**：`_do_phase_enter` 在写入新尝试记录前，若 `phases[phase]` 已存在（即这是同名 phase 的第 N+1 次尝试，N≥1），MUST 把该已存在记录已经产生的贡献值滚存进新记录的 `prior_attempts_duration_ms` 字段，不得丢弃：

```python
def _do_phase_enter(p, seq, phase, *, extra=None):
    ...
    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        if not entry.get("base"):
            ...
        phases = entry.setdefault("phases", {})
        existing = phases.get(phase)
        prior_ms = 0
        attempt_n = 1
        if existing:
            # 同名 phase 被重新进入：把上一条记录（无论 status=done 还是 failed）
            # 已产生的贡献值滚存，不丢弃（round-3 spec-fix 新增，修复 F1）。
            prior_ms = int(existing.get("prior_attempts_duration_ms") or 0)
            if existing.get("duration_ms") is not None:
                prior_ms += int(existing["duration_ms"])
            attempt_n = int(existing.get("attempt") or 1) + 1
        phases[phase] = {
            "status": "in-progress",
            "started_at": started_at,
            "started_ms": started_ms,
            "attempt": attempt_n,
            "prior_attempts_duration_ms": prior_ms,
            **extra,
        }
        captured["change_id"] = entry["change_id"]
        captured["base"] = entry["base"]

    _state.update_state(p.state_json, p.state_md, mutate)
    ...
```

`attempt`（1-based 尝试序号）与 `prior_attempts_duration_ms`（该 phase 名此前全部已结束尝试的时长之和）均为新增字段，向后兼容——历史记录（本 change 上线前落盘、无这两个字段）读取时按 `attempt=1`/`prior_attempts_duration_ms=0` 处理。`_do_phase_exit` **不改动**：仍只计算并写入*本次*尝试的 `duration_ms`（`done_ms - started_ms`），语义不变——"这次尝试跑了多久"与"这个 phase 名此前所有尝试总共跑了多久"是两个独立字段、职责分离；`state.md` 渲染（D2 既有 `total_duration_ms`）继续只读 `duration_ms`，行为不变（若未来需要在 `state.md` 展示全部尝试总和是另一个消费方的独立需求，不在本 change 范围内，Non-Goal 不扩大）。

**budget-check 读取侧同步改动**：D3 的 `_scoped_valid_phases` 新增对 `prior_attempts_duration_ms` 的合法性校验（非 `None` 时须为非 bool 的 `int`/`float` 且 ≥ 0，否则同样抛 `BudgetCheckDataError`——数据不可信同样 fail-closed，不静默当 0），并把参与求和的"贡献值"由单纯的 `duration_ms` 改为 `duration_ms + (prior_attempts_duration_ms or 0)`：

```python
def _scoped_valid_phases(phases: dict) -> dict:
    """按 D1 范围过滤 + 合法性校验 + 跨尝试合并求和（round-3 spec-fix 更新，修复 F1）。
    返回值直接是"phase 名 -> 已合并贡献值"的字典，供 total_duration_ms 求和。"""
    scoped = {k: v for k, v in phases.items() if _IN_SCOPE_PHASE_RE.match(k)}
    coalesced: dict = {}
    for k, v in scoped.items():
        entry = v or {}
        d = entry.get("duration_ms")
        prior = entry.get("prior_attempts_duration_ms")
        status_done = entry.get("status") in ("done", "failed")
        if prior is not None and (
            isinstance(prior, bool) or not isinstance(prior, (int, float)) or prior < 0
        ):
            raise BudgetCheckDataError(
                f"phase {k!r} 的 prior_attempts_duration_ms 非法：{prior!r}"
            )
        if d is None:
            if status_done:
                raise BudgetCheckDataError(
                    f"phase {k!r} 已标记完成但缺少 duration_ms"
                )
            continue  # 未完成 phase 允许没有 duration_ms（正常在途状态）
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d < 0:
            raise BudgetCheckDataError(
                f"phase {k!r} 的 duration_ms 非法：{d!r}"
            )
        # 贡献值 = 本次尝试时长 + 此前全部已结束尝试滚存时长（修复 F1）
        coalesced[k] = {"duration_ms": d + int(prior or 0)}
    return coalesced
```

`budget_check()` 内 `cumulative_ms = _state.total_duration_ms(scoped) or 0` 一行不变——`scoped` 现在直接是已合并贡献值的字典，`total_duration_ms` 本身（D2 既有约定）不改。

**求证"各自计入恰好一次"**：某 phase 名被进入 K 次（前 K-1 次均已结束并被覆盖，第 K 次为 `phases` 字典中现存的唯一记录）。第 i 次（i<K）尝试的时长在第 i+1 次进入时被滚存进新记录的 `prior_attempts_duration_ms`，逐次累加；因此第 K 次记录的 `prior_attempts_duration_ms` 恰好等于前 K-1 次尝试时长之和。budget-check 读取该 phase 名时只存在这一条现存记录，其贡献值 = 第 K 次 `duration_ms`（若已结束）+ `prior_attempts_duration_ms` = 全部 K 次尝试时长之和——每次尝试的时长恰好被计入累计一次，不重不漏，旧记录已被覆盖、不会作为独立条目被重复读取。

**Migration Plan 影响**：历史（本 change 上线前）落盘的 phase 记录不含 `attempt`/`prior_attempts_duration_ms` 字段；`_scoped_valid_phases` 对 `prior is None` 的既有记录按 `prior_attempts_duration_ms=0` 处理（"此前无滚存"），完全兼容、不需要任何回填迁移脚本。

### D11 — 结算观测：`_do_phase_exit` 内置纯观测检查（修复 F2，round-3 spec-fix 新增）

**问题**：D4 的 6 处门禁调用点全部发生在"某个尚未开始的 phase 即将启动"之前。若超限恰好发生在**最后一个会被执行的 phase**（典型情形：archive）执行期间，且该 phase 之后不再有下一个尚未开始的 phase 需要门禁检测——无论该 phase 是顺利成功归档，还是失败后经决策点直接收敛为终态（不再 force-archive）——则不会有任何后续的 `kapi phase budget-check` 调用发生，超限这一事实永远不会被检测、不会产生任何记录，违反"预算耗尽必须可观察"的无条件表述。

**修复（采纳编排者裁决的第一个选项：为每个 phase-exit 补一次纯观测结算检查）**：在 `pipeline.py::_do_phase_exit`（唯一的、覆盖 implement/review-rN/fix-rN/archive 全部四类 in-scope phase 的 phase-exit 收口函数——`_events._validate_phase` 已保证只有这四类 phase 名会走到这里）内部新增一次结算观测调用，在每次 phase-exit（无论 `status` 是 `"done"` 还是 `"failed"`）完成 state 落盘之后触发：

```python
def _do_phase_exit(p, seq, phase, *, status, extra=None, progress_updates=None):
    ...
    _state.update_state(p.state_json, p.state_md, mutate)
    ...
    # 结算观测（round-3 spec-fix 新增，修复 F2；round-4 spec-fix 更新，修复 F8）：纯观测，
    # 不得影响本次 phase-exit 的既有返回值/副作用（不向上传播异常、不改变返回体）。不调用
    # auto-decide、不改 progress.status。但结算检查自身失败 MUST NOT 完全静默——见 D13。
    _run_budget_settlement_observation_safely(p, seq, phase, captured["change_id"])
    return {"duration_ms": duration_ms, ...}
```

`_emit_budget_settlement_observation(...)` 本体（读取累计、比较预算、超限则 `emit_budget_exceeded(..., checkpoint="phase-exit-settlement")`）与 round-3 版本一致，不重复列出；**其调用方式由 round-4 spec-fix 的 D13 更新**（原 `try: ... except Exception: pass` 的双层安全包裹改为 `_run_budget_settlement_observation_safely`，见 D13——原地内联的裸 `except Exception: pass` 被该函数取代，语义变化仅限于"失败时是否留痕"，纯观测边界与失败不阻断的承诺不变）。

`events.py::budget_check()`（D3 门禁路径）的既有 `emit_budget_exceeded(...)` 调用同步新增 `checkpoint="phase-start-gate"` 字面量参数——两条调用路径均**硬编码**各自的 `checkpoint` 值，不经任何 CLI 参数传入，因此不构成"新增 CLI 参数"（`kapi phase budget-check` 的命令行接口本身零改动，`--seq`/`--phase` 两个既有必填参数不变）。`telemetry.py::EMIT_FIELD_CONTRACT["phase.budget_exceeded"]` 新增 `checkpoint` 字段（取值域 `{"phase-start-gate", "phase-exit-settlement"}`，见 D6），消费方（人工排查、telemetry 统计）据此字段区分"这条超限记录是否对应一次真实的门禁拦截"，满足"观测事件与门禁事件 MUST 可区分"的裁决要求。

**state 侧边界（round-5 spec-fix 新增，修复 F1）**：`_emit_budget_settlement_observation(...)` 只调用 `emit_budget_exceeded(..., checkpoint="phase-exit-settlement")`，MUST NOT 调用任何 `_state.update_state`/`state.set_progress` 类写入——即它不写 `progress[seq-1].reason` 或任何收敛性状态字段。这不是遗漏，而是 spec.md「预算耗尽必须可观察」Requirement round-5 拆分后的直接要求：telemetry 通道无条件留痕，state 收敛性 reason 字段仅在门禁（D3/D4，`phase-start-gate` checkpoint）实际阻止推进时才写入。因此"archive 跨线后成功归档"这一路径下，该 change 的 `progress[seq-1].status`/`reason` 保持其原有的归档终态，不会因结算观测检测到超限而被追加或覆盖任何"预算超限"相关的 reason 字符串；这次超限事件的唯一可查落点是 telemetry 的 `phase.budget_exceeded` 事件（`checkpoint="phase-exit-settlement"`）。

### D13 — 结算检查自身失败时的可观察性（修复 F8，round-4 spec-fix 新增）

**问题**：D11 原实现把 `_emit_budget_settlement_observation(...)` 的全部异常用裸 `except Exception: pass` 吞掉——但"预算耗尽必须可观察"这条 Requirement 本身没有对"结算检查自身失败"这一场景留出例外：若 `_emit_budget_settlement_observation` 内部的 `read_state`/`load_config`/`_scoped_valid_phases` 抛出异常（state 损坏、配置非法、`BudgetCheckDataError`），当前实现的行为是"既不产生超限记录、也不产生任何失败记录"——观测检查本身的失败变得不可见，这与它本要保证的可观察性直接冲突（语义评审 F8 指出的矛盾）。

**修复**：结算检查自身失败时，系统 MUST best-effort 留下至少一条可查的失败记录（telemetry）——telemetry 通道可用时 MUST 留痕；但这条"失败记录本身的写入"MUST NOT 反过来影响 `_do_phase_exit` 的既有返回值/副作用，即便留痕本身也失败（telemetry 通道不可用），也 MUST NOT 让该失败向上传播（round-5 spec-fix 更正措辞为 best-effort，修复 F2：此前"MUST 留下至少一条可查的失败记录"是无条件表述，但留痕依赖的通道本身也可能失败，双重失败时可观察性如实降级为无记录，见下方「Open Risk」新增条目，不为此新增独立可靠回退落点）。用双层 `try/except` 达成"至少尽力留痕，但留痕本身也不能变成新的失败点"：

```python
def _run_budget_settlement_observation_safely(p, seq, phase, change_id) -> None:
    """结算观测的唯一调用入口（round-4 spec-fix 新增，修复 F8）。纯观测边界不变：
    MUST NOT 阻断已完成的 phase-exit、MUST NOT 触发 auto-decide/收敛、MUST NOT 向
    _do_phase_exit 传播任何异常。但检测本身失败时 MUST 留一条可查的失败记录，
    不得完全静默——该记录的写入失败同样 MUST NOT 传播（双层保护）。
    """
    try:
        _emit_budget_settlement_observation(p, seq, phase, change_id)
    except Exception as exc:
        try:
            _telemetry.emit_budget_settlement_check_failed(
                proj_key=p.proj_key, canonical_proj_key=p.canonical_proj_key,
                run_ts=p.run_ts, change_seq=seq, change_id=change_id,
                phase=phase, error=type(exc).__name__,
            )
        except Exception:
            pass  # 留痕本身失败：吞掉，不得让这一层失败反过来影响 phase-exit
```

`telemetry.py::EMIT_FIELD_CONTRACT` 新增 `"phase.budget_settlement_check_failed"`：`{proj_key, canonical_proj_key, run_ts, change_seq, change_id, phase, error}`（`error` 字段取异常类名，不携带异常消息全文——对齐既有 `merge_state_error` 的 `error` 字段先例，避免把可能包含路径/配置细节的异常消息原文落进 telemetry）。`_CAGE_DEFS` 新增第四条：`{"name": "budget-settlement-check-failed", "kind": "phase.budget_settlement_check_failed", "trigger": None, "has_data": True}`——独立统计"结算观测本身失败了几次"，与"真实超限"（`wall-clock-budget-exceeded`）、"门禁查询失败"（`budget-check-failed`）分属不同笼子，互不污染。

**为什么不算破坏"纯观测"边界**：`phase.budget_settlement_check_failed` 事件的产生**不**改变 `progress[seq-1].status`、**不**调用 `auto_decide`、**不**影响 `_do_phase_exit` 的返回值——它只是让"结算检查失败"这一事实本身变得可查（`kapi telemetry cages`/事件流），与 D11 原本"纯观测、失败不阻断"的定位完全一致，只是把"完全静默"改为"记录后仍不阻断"。这与门禁路径（D9）的 fail-closed 刻意不同：门禁失败必须拒绝放行（阻断推进），结算检查失败只需要"被看见"，不需要"阻断"——F8 指出的矛盾正是"必须可观察"与"完全静默"之间的冲突，不是"必须可观察"与"不得阻断"之间的冲突，因此修复只需要补一条记录，不需要引入任何新的收敛逻辑。

**为什么放在 `_do_phase_exit` 而非在 kapi-run.md 的 6 个门禁插入点旁再手工加观测调用**：`_do_phase_exit` 是全部四类 in-scope phase（含每一轮 review-rN、每一轮 fix-rN 的退出点——D4 的 6 处门禁只覆盖各自的"下一个 phase 启动前"，粒度是"即将启动"而非"每一个已结束"）的唯一收口点，天然、无遗漏地覆盖"每一个已结束 phase"，不需要编排者（kapi-run.md）逐一手工插入、不会因为下一次改动 kapi-run.md 而被遗漏——比在 bash 脚本里再手工加对称的观测调用更不容易复发"漏插入点"类问题（这正是 F1 在 round-1/round-2 中反复出现的模式：新增调用点被遗漏)。因此本轮修复 **不需要对 `plugins/kapi/commands/kapi-run.md` 做任何改动** 即可满足 F2；6 处既有门禁调用点（D4）保持不变。

**失败静默的边界**（round-5 spec-fix 更新，修复 F2：删除与 D13 矛盾的过期描述——此前表述称异常"均在 `_do_phase_exit` 处被 `except Exception: pass` 吞掉"，未提及 D13 引入的留痕尝试，与本节上方"MUST best-effort 留痕"的新流程不一致）：`_emit_budget_settlement_observation` 内部任何异常（state 不可读、config 非法、`BudgetCheckDataError`）均由 `_run_budget_settlement_observation_safely`（本节）先尝试通过 `emit_budget_settlement_check_failed` 留痕（best-effort）；若这条留痕本身也失败，则在内层 `except Exception: pass` 处被吞掉，不向 `_do_phase_exit` 传播。无论是否成功留痕，均 MUST NOT 让异常反过来影响 `_do_phase_exit` 的既有返回值/副作用——这是刻意设计，不是掩盖 bug：结算观测是可见性增强，不是安全门；`_do_phase_exit` 的核心职责（落盘 phase-exit 结果）已经在此之前完成，MUST NOT 因为一次观测性质的额外调用失败（或该失败的留痕动作本身再次失败）而让整个 phase-exit 操作报错、进而级联影响调用方（`record_implement`/`record_fix`/`run_archive`）的返回值。真正的安全门（fail-closed）仍然只存在于 D9 描述的门禁路径。双重失败（结算检查失败 + 留痕也失败）时，本次事件的可观察性降级为"无记录"，这是一个已知、如实记录的 Open Risk（见下方「Open Risk」一节新增条目），MUST NOT 为这一纯观测路径新增独立的可靠回退持久化机制——那会引入新的持久化落点与新的失败面，与本 change「笼子最小化」的定位不符。

### D12 — `_is_systemic_block` 占比规则排除 budget-exhausted（修复 F3，round-3 spec-fix 新增）

**问题**：`auto_decide.py::_is_systemic_block` 的规则 2（skipped-auto 占比 ≥ `SYSTEMIC_SKIP_RATIO` 且绝对数量 ≥ `SYSTEMIC_SKIP_MIN` → 判定系统性阻塞）对 `progress` 中全部 `status == "skipped-auto"` 的 entry 一视同仁地计数，不区分 `skipped_reason`。D5 已确保 `budget-exhausted` 自身的决策分支在系统性检测判断**之前** `return`（不触发规则 1 的"连续同 trigger"判定），但规则 2 是**其它 trigger** 的决策（例如某个真实的 `implementer-failed`）调用 `_decide()` 时才会跑到的、对**全局 progress** 的统计——此时之前若干个 change 因预算耗尽被跳过留下的 `status=skipped-auto` 记录仍会被规则 2 计入分子分母，可能在与一个无关的真实失败叠加后越过阈值，让"预算耗尽不计入跨 change 系统性阻塞判定"这条 Requirement 在规则 2 的路径上失效——这正是 F3 指出的缺口：spec.md 只用连续同 trigger 的 Scenario 验证了排除，未覆盖占比维度。

**修复**：规则 2 的分子（skipped 计数）与分母（total）均排除 `skipped_reason == "budget-exhausted"` 的 entry，视其为"未参与本次判定"：

```python
def _is_systemic_block(progress: list[dict], trigger: str) -> bool:
    if not progress:
        return False

    # 规则 1（不变）：同一 trigger 连续出现……

    # 规则 2：skipped-auto 占比——排除因预算耗尽被跳过的 change
    # （round-3 spec-fix 新增，修复 F3）。budget-exhausted 是设计内软阈值命中，
    # MUST NOT 参与系统性阻塞判定的任何检测维度（spec.md「预算耗尽不计入跨 change
    # 系统性阻塞判定」Requirement，round-3 spec-fix 明确该排除适用于全部维度，
    # 不只是规则 1）；budget-check-failed（基础设施异常）不享受此排除，正常计入
    # （与 D9 的既有区分一致）。
    def _is_budget_exempt(e: dict) -> bool:
        return e.get("status") == "skipped-auto" and e.get("skipped_reason") == "budget-exhausted"

    skipped = sum(
        1 for e in progress
        if e.get("status") == "skipped-auto" and not _is_budget_exempt(e)
    )
    total = sum(1 for e in progress if not _is_budget_exempt(e))
    if total and skipped >= SYSTEMIC_SKIP_MIN and skipped / total >= SYSTEMIC_SKIP_RATIO:
        return True

    return False
```

**为什么分母也排除，而不是只排除分子**：若只排除分子（不计入 skipped 计数）但保留分母（仍计入 total），预算跳过的 change 会稀释比例、人为压低 ratio，反而可能**掩盖**一批真实失败已达阈值的情形（分母被抬高，同样数量的真实失败算出的占比更小，更难触发）——这与"budget-exhausted 完全不参与该判定"的语义不符，也不是"从判定中排除"应有的效果。分子分母同时排除，等价于"只针对非预算跳过 change 子集重新计算一次系统性阻塞判定"，这是对"不计入判定"最忠实的实现（与 D5 对规则 1 的处理方式一致——`budget-exhausted` 自身的决策直接不参与规则 1 的计数逻辑，不是被弱化计数）。

**边界情况**：若排除后 `total == 0`（即 progress 中全部 entry 都是预算耗尽跳过），规则 2 直接判定 `False`（不构成系统性阻塞）——纯预算耗尽的连续跳过本就应当被规则 1 与规则 2 双双豁免，这与既有"连续多个 change 命中预算不触发整体中止" Scenario 一致。

## Open Risk（MUST NOT 隐去）

**round-4 spec-fix 重写（修复 F5）**：此前版本用 implement p95 = 14303s 估算"最坏约 12-13 小时"，这是把一个分位数误当成确定性上界——p95 意味着仍有约 5% 的 phase 比它更长，从观测分位数推不出任何有限的最坏情况保证。本节改为**只从既有确定性机制的参数推导**，不再使用任何观测分位数冒充上界。

**逐 phase 类型核验既有机制能否给出确定性上界**（D-2 只裁决"不掐断正在运行的 phase"，不改变各 phase 类型已有的机制性约束；本节只是引用既有参数做分析，不产生任何新的代码耦合，见下方「与 D-2 的边界」）：

1. **implement / fix-rN（agent 派发，经 `kapi agent timeout-budget`）**：单次 agent 调用的 timeout 渐进退避为 `min(1800 × 1.2^r, 3600)`（`r` = 第几次重试，0-based），最多 5 次尝试（`r=0..4`）后 `exhausted=true`、不再重派、转 auto-decide 收敛。5 次尝试的 timeout 依次为 1800s / 2160s / 2592s / 3110s / 3600s，**总和 = 13262s ≈ 3.68 小时**——这是 kapi-run.md 把该值作为 `Agent ... timeout=$TIMEOUT_SEC` 传给 Task 工具、由工具本身强制执行超时的既有机制（3a/3b 段既有代码，非本 change 新增），因此单个 implement 或单个 fix-rN 这一个 phase 名，在其被判定 `exhausted` 之前，agent 执行时间存在一个约 3.68 小时的确定性机制上界。
2. **review-rN（codex 派发，经 `portable-timeout` 子进程包裹）**：`kapi review run` 的 `--timeout`（默认 900s）与 `--retries`（默认 1，即 `attempts = retries + 1 = 2` 次尝试）由 `_portable_timeout_bin` 强制 kill 子进程（`src/kapi/pipeline.py`），默认配置下单个 review-rN 的最坏耗时 ≈ 2 × 900s = 1800s ≈ 0.5 小时；这两个参数是项目可配置的既有 CLI 默认值，非本 change 新增。
3. **archive**：`run_archive`（`src/kapi/pipeline.py`）内的 `git`/`openspec` 子进程调用（如 `_git_head`）通过 `subprocess.run` 执行，**未配置 timeout 参数**——现有基础设施不提供强制 kill archive 阶段的机制。archive 是确定性本地命令（无 LLM 参与），历史数据中未观测到 archive 是墙钟长尾的来源（长尾三个 change 全部来自 implement + fix，见 proposal 动机数据；archive 的既有问题是 20.4% 失败率，不是耗时，且失败率处理是本 change 明确的 Non-Goal），但**本 change 无法从既有机制里为 archive 阶段推出一个有限的确定性上界**。

**结论（如实陈述，MUST NOT 用观测分位数冒充）**：

- implement/fix-rN 单个 phase 名的 agent 执行时间存在机制性上界 ≈ 3.68 小时（该上界来自既有 `timeout-budget` 机制，非本 change 引入）；review-rN 单个 phase 存在机制性上界 ≈ 0.5 小时（默认配置）。
- archive 阶段**不存在**由既有基础设施强制执行的确定性上界。
- 因此：**本 change 不对"一个完整 change 的最坏总墙钟"提供一个有限的、确定性的硬上界**——D-2 裁决的"预算耗尽点 + 一个完整 phase"这一收敛点，对 implement/fix-rN/review-rN 三类 phase 而言有一个可推导的机制性上限（约 0.5～3.68 小时的追加时间，取决于耗尽点恰好落在哪类 phase），但若耗尽点恰好落在 archive 执行期间，追加时间在理论上无限（尽管历史数据中从未观测到 archive 本身构成墙钟风险）。可测试的保证仅限于 D4 已兑现的"检测到超限后不再启动下一个尚未开始的 phase"这一门禁本身（spec.md「累计墙钟预算门禁只作用于 phase 之间」Requirement 的既有 Scenario），不延伸为任何总墙钟的数值承诺。

**与 D-2 的边界（避免被误判为违反 D-2）**：D-2 禁止的是在**代码层**把剩余累计预算折算进某次 spawn 的 timeout 上限、从而在运行时把两个预算层级耦合起来。本节只是在**设计文档层**引用 `timeout-budget`/`portable-timeout` 两个既有机制已经公开的参数，做一次静态、事后的分析性推导，不产生任何新的代码依赖、不修改任一机制的实现或调用方式——D3/D4/D9-D12 的实现均未读取或引用 `agent.py::timeout_budget`/`record_timeout` 的任何字段或函数（tasks.md 13.5/13.6 已有确定性核验）。分析引用与代码耦合是两回事，此处只做前者。

**为什么接受"不提供总墙钟硬上界"这一现状**（D-2 已裁决"不掐断正在运行的 phase"，此处补充这一现状本身可接受的理由）：

1. 相对现状最长 109.7 小时的长尾，即便没有一个可数值化的硬上界，门禁本身（D4 覆盖全部 6 处 phase-start、D11 覆盖全部 phase-exit 结算观测）已经把"预算耗尽后还能继续吃掉任意数量下一个 phase"的缺口彻底堵上——每一次预算耗尽最多只能再"搭便车"一个已经在执行的 phase，不会像现状一样反复吃掉 20+ 个后续 phase。
2. 要把 archive 也纳入有限上界，需要给 `run_archive` 的子进程调用新增 timeout 机制——这是与本 change 主题（累计墙钟门禁）正交的独立工程量，且历史数据未显示 archive 是耗时风险来源，追加这一工程量不划算，留给未来若有数据支撑再单独立项。
3. 要把剩余最坏时间进一步压到"恰好 8 小时"，需要把剩余累计预算折算成本次 spawn 的 timeout 上限，这意味着单次 agent `timeout-budget` 与累计墙钟预算两个层级必须互相感知——这是 D-2 明确否决的耦合，复杂度收益比不划算。
4. 本设计从一开始就没有承诺"精确 8 小时截止"，而是"足够简单、足够可观察、把无限长尾变成有限次数的门禁拦截"——这与 8 小时本身也只是一个软阈值（非法规硬限）的定位一致。

## Migration Plan

1. 全部为新增字段/新增 CLI 子命令/新增 trigger/新增 telemetry kind，`plan-state.json` 的 `schema_version` 不变——包括 round-3 spec-fix 新增的 `phases[phase].attempt`/`phases[phase].prior_attempts_duration_ms`（D10，修复 F1）、`phase.budget_exceeded` 事件新增的 `checkpoint` 字段（D11，修复 F2）、round-4 spec-fix 新增的 `phase.budget_settlement_check_failed` telemetry kind（D13，修复 F8）：均是在既有结构上新增字段/新增 kind，不改变既有字段的类型或含义，历史记录缺失这些字段时按 D10/D11 描述的默认值（`prior_attempts_duration_ms=0`）兼容读取，无需回填迁移脚本。
2. `[coder].wall_clock_budget_hours` 未配置时默认 8.0，历史项目级 TOML 文件无需任何改动即可继续工作。
3. `category_recurrence_after_sweep_claim` 历史 telemetry 事件（已落盘的 jsonl 行）不做任何清理或迁移——它们是 append-only 历史记录，`_CAGE_DEFS` 本就未登记该 kind（不参与 `kapi telemetry cages` 统计），移除 `EMIT_FIELD_CONTRACT` 登记只影响**未来**的结构不变量测试（`tests/test_structural_invariants.py` 只扫描当前代码里的 `emit_event(...)` 调用点字面量，不回溯历史文件），历史文件保持原样、不引发任何读取错误（消费方对未知字段/未知 kind 均是宽松读取）。
4. 回滚：移除本 change 的全部增量代码即可；`wall_clock_budget_hours` 配置项即使残留在某项目的 TOML 文件里，对不认识它的旧版本 `load_config` 也无影响（`coder_raw.get(...)` 式解析对多余键宽松忽略）。

## Risks / Trade-offs

- **[8 小时是否适合所有 change]** 中位数 change 仅 0.6 小时，8 小时预算对绝大多数 change 是形同虚设的软兜底，不影响日常使用；仅在异常长尾场景生效，符合"不打扰健康路径"的设计目标。
- **[phase 边界判定后仍可能追加一个完整 phase 的耗时，且该追加量并非对所有 phase 类型都有确定性上界]** 门禁已覆盖全部 6 处 phase-start 事件（D4，修复 F1，不再有"跳过某个调用点"的缺口），但判定本身仍只发生在 phase 边界，不掐断正在执行的 phase（D-2 裁决）——implement/fix-rN/review-rN 三类 phase 的追加耗时有既有机制给出的机制性上界（约 0.5～3.68 小时，round-4 spec-fix 更正，修复 F5），archive 无既有机制上界（理论无限，但历史数据未显示其为耗时风险）；已在 Open Risk 一节详细展开，不重复。
- **[门禁查询失败与真实超限依赖两条独立的 reason 前缀区分]** `budget-check-failed`（查询失败）与 `budget-exhausted`（真实超限）落盘的 reason 字符串前缀不同（D9，修复 F2），消费方（人工排查、telemetry 统计）必须按前缀区分，不能只看"该 change 被 skip 了"就假定是预算超限——这是本 change 引入的一个新的、需要消费方知晓的约定，已通过 D9 的字符串前缀设计与两个独立 `_CAGE_DEFS`/trigger 降低误读风险。
- **[`--phase` 参数依赖调用方正确传入]** `budget-check` 的 `--phase` 仅用于 reason 字符串与 telemetry 上下文，不参与累计值计算本身（D3），即使调用方传错 phase 名（只要满足 `VALID_PHASE_RE` 格式即可通过校验），也只影响可观测性文案的准确度，不影响判定正确性——真正的判定完全基于该 change 已落盘的全部 `phases` 求和。
- **[拆除 `category_recurrence` 后损失了什么]** 明确损失："自报之后又复现"这一具体信号不再被检测、不再强制升级 fix prompt 格式、`unsubstantiated` verdict 不再出现在 spec-report。用户已在 proposal 动机数据中给出复发率数据支撑此判断（856 次/14 天复发，信号本身不可信）；`category_streaks`（连续 streak）机制仍然覆盖"同一 category 反复出现"这一更粗粒度但更可信（不依赖自报，直接读 review 结果）的信号，不是完全裸奔。
- **[state 收敛性 reason 与 telemetry 可观察性职责分离，二者语义不完全等价]**（round-5 spec-fix 新增，修复 F1）"跨线但已顺利归档/已因其它原因收敛"的 change，其运行状态（`progress[seq-1].reason`）中不会出现"预算超限"这一原因标识，只有 telemetry 事件（`phase.budget_exceeded`, `checkpoint="phase-exit-settlement"`）可查——只查 state 的人工排查路径会漏看这类"未阻断推进的超限"，必须同时查 telemetry 才能获得完整图景。这是刻意裁决而非疏漏：state 的收敛性 reason 字段本质是"这个 change 为什么停在这里"的解释，若结算观测（未阻断任何推进）也写入该字段，会让 state 出现"标注了超限原因但 change 其实正常收敛完成"的自相矛盾记录，比"两个通道各自忠实反映各自事实"更容易误导人工排查。
- **[结算检查失败 + 留痕通道自身也失败时，该次事件完全不可观察]**（round-5 spec-fix 新增，修复 F2）结算检查是纯观测路径，其失败留痕（`emit_budget_settlement_check_failed`）依赖与其它 telemetry 事件相同的底层写入机制；若该机制本身在这一刻不可用（如磁盘/日志基础设施故障），则这次"结算检查失败"事件本身也不会留下任何记录——可观察性从"best-effort 留痕"进一步降级为"完全无记录"。这一情形被判定可接受、不追加独立可靠回退落点，理由：(a) 结算检查本身就是"预算耗尽必须可观察"的加固措施，不是安全门，其失败不影响任何 phase 的实际推进结果；(b) 触发条件是两个独立故障同时发生（结算检查本身失败 + telemetry 写入本身也失败），概率远低于任一单独故障；(c) 为一个纯观测路径的双重失败新增第二套持久化机制，与本 change「笼子最小化」的定位相悖，且会引入新的持久化落点与新的失败面，成本明显高于收益。

## Open Questions

无。六条关键裁决已在 Pattern Mapping 段落记录并在 Decisions D1-D8 中兑现；D9 为 round-1 spec-fix 新增（修复 F2），不改变原六条用户裁决，只是把 D3 已经隐含的"查询失败必须保守停止"（Context 一节已提及）落实为可测试契约。round-2 spec-fix 在 D2/D3/D9 补充了范围过滤与合法性校验细节（修复 F3）、在 spec.md 与 D9 中显式区分"预算耗尽"与"门禁查询失败"两类触发在系统性阻塞检测中的不同参与方式（修复 F2）、在 `spec-report` capability 新增 MODIFIED delta 收窄自报核验 verdict 取值域（修复 F1）——三处均是对既有裁决的精确化与一致性收敛，不引入新的用户裁决点，不扩大范围。

round-3 spec-fix 新增 D10（修复 F1：同名 phase 重复尝试的持久化契约扩展，`attempt`/`prior_attempts_duration_ms` 字段）、D11（修复 F2：`_do_phase_exit` 内置纯观测结算检查，覆盖终末 phase 跨线后无下一 phase 供门禁检测的缺口，采纳编排者裁决第一个选项）、D12（修复 F3：`_is_systemic_block` 占比规则排除 budget-exhausted）——三者均是对既有裁决（D-2/D-4/预算耗尽必须可观察/预算耗尽不计入系统性阻塞判定）在更细粒度场景下的精确化落实，不引入新的用户裁决点，不与既有 D1-D9 冲突，且严格遵守范围纪律：不与单次 agent timeout-budget 耦合（D10 只调整 `_do_phase_enter`/`budget-check` 内部字段，不触碰 `agent.py`）、不为 spec 侧 phase 新建计时落点（D10/D11 均只作用于 `progress[seq-1].phases` 覆盖的四类既有 in-scope phase）、不新增 CLI 参数（D11 的 `checkpoint` 字段由代码路径硬编码，不经任何新增或既有 CLI flag 传入）、不扩到 `max_rounds`/`verify-tests-rerun`/telemetry cages 观测偏差/archive 失败率。

round-4 spec-fix：无新增 Decision 编号变化 D-2/D-4 之外的用户裁决点，仅做四处精确化收敛——(a) 统一"不新建持久化落点"的表述口径为"不新建独立计时存储，但扩展既有 phase 记录的 attempt/prior_attempts_duration_ms 字段"（Goals 一节与不变量 3 自问一节，修复 F1，与 proposal.md Impact 保持一致）；(b) tasks.md 2b.4 修正为"历史格式记录被重新进入时，旧记录的 duration_ms 仍必须滚入 prior_attempts_duration_ms，不得整体归零"（修复 F2）；(c) tasks.md 3.13/3.14 显式区分终态集合（`done`/`failed`）与在途集合，新增 `status=failed` 缺 `duration_ms` 必须报错的测试任务（修复 F3）；(d) Open Risk 一节整段重写，弃用 p95 分位数推导，改用 `timeout-budget`/`portable-timeout` 两个既有机制的确定性参数推导（implement/fix-rN ≈3.68h、review-rN ≈0.5h 的机制性上界），并如实声明 archive 无既有机制上界、本 change 不提供总墙钟硬上界（修复 F5）；(e) 新增 D13，结算检查自身失败时新增 `phase.budget_settlement_check_failed` telemetry 事件留痕，不再完全静默，但保持纯观测边界不变（修复 F8）。均是对既有裁决表述精确度的收敛，不改变任何 D-1~D-6 的实质裁决。

round-5 spec-fix（编排者裁决消解 F1/F2 两条矛盾，无新增 Decision 编号变化 D-2/D-4 之外的用户裁决点）：(a) 重写 spec.md「预算耗尽必须可观察」Requirement，把可观察性拆分为两条职责分离的通道——telemetry 通道无条件覆盖全部跨线情形，state 收敛性 reason 字段仅在门禁实际阻止推进时才写入，消解此前"无条件 state 可查"与"结算检查纯观测不触发状态收敛"的直接冲突（修复 F1）；D11 补充"state 侧边界"段落与两条 Scenario 显式声明跨线但已归档/已因它因收敛的 change 不在 state 里留下预算超限 reason；(b) 把结算检查失败的留痕义务由无条件 MUST 改为 best-effort（telemetry 通道可用时 MUST 留痕），新增"结算检查失败 + 留痕也失败"的双重失败 Scenario 与对应 Open Risk 条目，如实声明此时可观察性降级为无记录，且明确 MUST NOT 为此新增独立可靠回退落点（修复 F2）；(c) 删除 D13 末尾与新流程矛盾的过期"裸吞异常"描述，改为反映 best-effort 留痕的实际行为。
