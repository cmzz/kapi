## Why

`kapi telemetry`（近 14 天，3114 事件 / 269 change / 1013 小时 phase 时间）显示：中位数 change 仅 0.6 小时、4 轮，健康；但前 3 个 change 吃掉 312 小时（31%），最长单 change 跑了 **109.7 小时**、只有 4 轮——长尾与轮数无关，是**单 phase 墙钟失控**（implement p50=2565s / p95=14303s，叠加既有单次 agent `timeout-budget` 渐进退避最多 5 次重试仍可能反复重派）。今天没有任何机制在一个 change 累计跑到 109.7 小时时喊停：既有 `timeout-budget` 只管**单次 agent 调用**的超时重试，不管**跨 phase 累计**；人在长时运行中也看不见这个累计值，直到 telemetry 事后聚合才发现。

同一批 telemetry 里另一个高频噪音信号是 `category_recurrence_after_sweep_claim`（近 14 天触发 856 次、跨 6 周 1101 次）：这是"fixer 自报某 category 已扫完，但下一轮又复现"的确定性检测，复发率如此之高说明**自报这个信号本身不可信**——继续监管一个不可信的自报，只是在给噪音加码，不产生真实防护价值。两件事同属一个主题：让 harness 依据可信、落盘的结构化事实（不变量 2）判断"什么时候该停、什么时候该信"，而不是依赖自报或事后聚合。

## What Changes

- 新增 **per-change 累计墙钟预算**：默认 8 小时，可通过项目级 TOML（`[coder].wall_clock_budget_hours`）配置；累计口径 = 该 change 在 `STATE_JSON.progress[seq-1].phases` 已落盘的 `duration_ms + prior_attempts_duration_ms` 求和（implement / review-rN / fix-rN / archive；`prior_attempts_duration_ms` 是本 change 在既有 phase 记录结构上新增的滚存字段，见下方 Impact，round-4 spec-fix 统一口径，修复 F1）。
  - 新增确定性查询命令 `kapi phase budget-check --seq N --phase <name>`，在**每一个**"即将启动一个尚未开始的 phase"之前调用（implement / review-r0 / 每轮 fix / 每轮 review / archive / force-archive 重试，共 6 处插入点，无遗漏），返回 `{ok, cumulative_ms, budget_ms, exceeded}`。
  - 收敛点是 **phase 之间的门禁**：允许当前正在执行的 phase 跑完，下一个 phase MUST NOT 开始。MUST NOT 与既有单次 agent `timeout-budget` 机制联动或耦合。
  - 新增 `auto_decide.VALID_TRIGGERS` 触发器 `budget-exhausted`：`--auto` 档经 `kapi auto-decide --apply` 落 `skipped-auto`（不给 retry 机会）；交互档直接落 `needs-user-decision`，**MUST NOT** 用 `AskUserQuestion` 询问是否续跑。两档都停，不自动继续、不自动 archive。
  - `budget-exhausted` 排除在 `_is_systemic_block` 的跨 change 系统性阻塞检测之外（同 `merge-evicted`/`archive-failed` 的既有专门契约形态）。
  - **门禁查询失败时 fail-closed**：新增 `auto_decide.VALID_TRIGGERS` 触发器 `budget-check-failed`——当 `budget-check` 查询本身失败（state 不可读、`--seq` 越界、预算配置加载失败、返回结果缺字段/字段类型非法）时，MUST NOT 视为未超限而放行下一 phase；`--auto` 档落 `skipped-auto`（参与常规系统性检测，不比照 `budget-exhausted` 豁免），交互档直接落 `needs-user-decision`（同样 MUST NOT `AskUserQuestion`）；落盘的原因字符串前缀（`budget-check-query-failed-*`）与真实超限（`budget-exhausted-*`）严格区分，不得误报。
  - 预算耗尽必须可观察：新增独立 telemetry 事件（`phase.budget_exceeded`，检测时刻即发，与后续走 auto/interactive 哪条路径无关）+ 复用既有 `auto_decide.decision` 事件（`--auto` 档路径天然携带 `trigger=budget-exhausted` 或 `trigger=budget-check-failed`）。
- 拆除 **`category_recurrence_after_sweep_claim` 自报监管机制**：移除复现检测计算（`trend.py::recurred_categories`/`recurred_category_names`）、fix prompt 中"复现/未被证实"强制穷举文案分支、review phase-exit 现场重算+emit 逻辑、`spec_report.py` 的 `unsubstantiated` verdict 判定与呈现。
  - **不拆除**：`category_streaks`（连续 streak 强制穷举，独立机制，无数据支撑拆除）、`categories_scanned` 字段本身（RESULT 契约的自报事实字段，仍供 lessons 前馈等消费方使用）。

## Capabilities

### New Capabilities

- `wall-clock-budget-gate`：per-change 累计墙钟预算的口径定义、查询命令契约、超限后的双档收敛语义（auto 落 skipped-auto / 交互落 needs-user-decision，均不自动继续）、系统性阻塞检测排除、可观察性（telemetry + state）。

### Modified Capabilities

- `coder-category-streak-sweep`：移除"自报扫描声明的确定性复现检测"与"存在复现信号的 category 在下一轮 fix prompt 无条件强制穷举清单"两条 Requirement（连同其 Scenario）；"连续计数与复现判定均只读该 change 自身已落盘的逐轮数据" Requirement 裁剪掉对复现判定的引用，只保留连续计数（streak）部分。"连续同 category 达阈值触发强制穷举落点清单"与"阈值可配置，默认值为 2"两条 Requirement 不变。
- `spec-report`（round-2 spec-fix 新增，修复 F1）：`category_recurrence_after_sweep_claim` 拆除后，"自报核验（确定性）" Requirement 的 `categories_scanned` 核验分支不再现场重算复现证据、不再产生 `unsubstantiated` verdict；verdict 收窄为 `ok`/`warn`/`unverifiable` 三态，`_aggregate_self_report_verdict` 的汇总优先级相应退化为 `warn > unverifiable > ok`。

## Impact

- **新增**：`kapi phase budget-check` CLI（`src/kapi/events.py` 或等价模块新增 `budget_check()` handler + `src/kapi/cli.py` 注册子命令）；`CoderConfig.wall_clock_budget_hours` 配置字段（`src/kapi/config.py`）；`auto_decide.py` 新增 `budget-exhausted`、`budget-check-failed` 两个 trigger 与各自专属 `_decide` 分支；`telemetry.py` 新增 `phase.budget_exceeded` 事件契约（含 `checkpoint` 字段，区分门禁拦截 vs 结算观测）、`emit_budget_exceeded()`、`phase.budget_settlement_check_failed` 事件契约与 `emit_budget_settlement_check_failed()`（round-4 spec-fix 新增，修复 F8：结算检查自身失败时的可观察性）、四条 `_CAGE_DEFS` 登记（`budget-exhausted` / `wall-clock-budget-exceeded` / `budget-check-failed` / `budget-settlement-check-failed`）；`STATE_JSON.progress[seq-1].phases[<phase>]` 新增两个持久化字段 `attempt`（1-based 尝试序号）与 `prior_attempts_duration_ms`（该 phase 名此前全部已结束尝试的滚存时长，`pipeline.py::_do_phase_enter` 写入，round-4 spec-fix 明确列出，修复 F1——这是对既有 phase 记录结构的扩展，不是零持久化变更）；`pipeline.py::_do_phase_exit` 新增一次纯观测结算检查调用（`_run_budget_settlement_observation_safely`，失败留痕不阻断，修复 F2/F8）。
- **修改**：`state.py::_total_duration_ms` 提升为公开的 `total_duration_ms`（供新 budget-check 复用，不第三次重复实现同一段求和逻辑）；`plugins/kapi/commands/kapi-run.md` 3a/3b/3c/3d 段新增 6 处 budget-check 调用点（含循环体内 fix 之后的 review、force-archive 重试，无遗漏，修复 F1）、每处调用点均先做 `.ok`/字段类型的 fail-closed 校验再判断 `.exceeded`（修复 F2）、3d 决策表新增 `budget-exhausted`/`budget-check-failed` 两行与其专属（不经标准 3d AskUserQuestion 分叉）收敛描述。
- **移除**：`trend.py::recurred_categories`/`recurred_category_names`/`_fix_scanned_ordered`/`_parse_scanned_csv`；`coder.py`/`agent.py` 两处 fixer prompt 渲染调用点的 `recurred_categories=` 参数与其计算；`templates.py::render_fixer`/`_render_escalation_section` 的 `recurred_categories` 参数与复现文案分支；`pipeline.py::_do_review_phase_exit_and_trend` 的复现前后差集计算与 telemetry emit 循环；`telemetry.py::emit_category_recurrence` 与其 `EMIT_FIELD_CONTRACT` 登记；`spec_report.py::_verify_categories_scanned`/`_aggregate_self_report_verdict` 的 `unsubstantiated` verdict 分支与 markdown 呈现段。
- **测试**：`tests/test_trend.py`、`tests/test_templates.py`、`tests/test_pipeline.py`、`tests/test_spec_report.py`、`tests/test_telemetry*.py`、`tests/test_auto_decide*.py`、`tests/test_config.py`、`tests/test_events.py`（或等价新文件）需同步新增/裁剪。
- **不涉及**：`src/kapi/agent.py` 的单次 agent `timeout-budget`/`record-timeout` 机制本身（不改其函数、不与其耦合）；`max_rounds`/`max_rounds_large`；`verify-tests-rerun` 笼子；`categories_scanned` 字段与 `category_streaks` 机制；`kapi telemetry cages` 的观测路径偏差；`archive` 失败率处理；治理/自治理设计。

## Non-Goals

- **不覆盖 spec 侧 phase**：`spec_interrogate`/`spec_write`/`spec_fix-rN`/`spec_review-rN` 不在累计墙钟范围内（D-1 裁决）——这几个 phase 的计时与 `STATE_JSON.progress` 完全解耦，落在独立的 `run_dir/spec-<change_id>/timeout_state.json`；近 14 天 spec_review 仅占 1013 小时中的 37.4 小时（3.7%），长尾三个 change（109.7h/109.6h/92.7h）全部来自 implement + fix，为 3.7% 的成本新建一套跨数据源聚合的持久化落点不划算。
- **不掐断正在运行的 phase**：预算超限时允许当前 phase 跑完，只阻止下一个 phase 开始；MUST NOT 把剩余预算折算成本次 spawn 的 timeout 上限，MUST NOT 与既有单次 agent `timeout-budget` 机制产生任何耦合（D-2 裁决）。
- **不新增 CLI 参数**：默认预算 8 小时只能通过项目级 TOML 配置，MUST NOT 写入 `openspec/project.md`（D-5 裁决）。
- **不调整 `max_rounds`/`max_rounds_large`**：长尾问题的成因是单 phase 墙钟，不是轮数，调轮数上限治不到根因。
- **不触碰 `verify-tests-rerun` 笼子**：`cage-retention-policy` 已裁决 retained（近 14 天触发 71 次，占 implement 失败 78%，是唯一在抓真问题的笼子），本 change 不动它。
- **不一并拆除 `categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制**：前者是 RESULT 契约的自报事实字段（lessons 前馈等消费方仍需要），后者是独立机制且没有任何复发/失控数据支撑拆除（D-6 裁决，按不变量 3"硬轨应被真实方差打出来"，没被数据打中的就不动）。
- **不处理 archive 20.4% 失败率**、**不修 `kapi telemetry cages` 的观测路径偏差**、**不触碰治理/自治理设计**：均为独立于本主题的既有问题，留给各自 change。
