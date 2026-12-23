## MODIFIED Requirements

### Requirement: 自报核验（确定性）

报告 MUST 含「自报 vs 观测」小节，对 coder 每个 `fix-rN` 轮的自报做确定性对账：

- `regressions_added`：以该 fix 轮的 commit range 为准，判定 diff 是否触及测试文件（测试文件识别用**通用启发式**——路径/文件名含 `test`/`spec` 等；缺 commit range 时不判定）。声明了但该轮 diff 未触及测试文件 → `warn`；一致 → `ok`；缺 commit/range/自报数据 → `unverifiable`。
- `categories_scanned`：以整个 change 聚合，与该 change 实际出现的 review category（来源 MUST 明确为 `categories_seen`）对照。自报覆盖了全部实际出现 category → `ok`；有遗漏 → `warn`；自报缺失 → `unverifiable`。

核验 MUST 为纯确定性（不调 LLM、不 spawn agent）；数据不足以判定时 MUST 标 `unverifiable`，MUST NOT 误报为 `warn`；MUST NOT 扩展到任何项目特定测试规范。verdict 取值域收窄为 `ok`/`warn`/`unverifiable` 三态，MUST NOT 产生 `unsubstantiated` 判定——原先"该 change 现场重算复现证据、复现即判 `unsubstantiated` 且优先级高于 `warn`"的分支随 `category_recurrence_after_sweep_claim` 自报监管机制一并拆除（该机制近 14 天触发 856 次，复发率过高证明"自报已扫完"信号本身不可信，见 `coder-category-streak-sweep` capability 对应 REMOVED Requirement 的 Reason）；`_aggregate_self_report_verdict` 的汇总优先级相应退化为 `warn > unverifiable > ok`。

#### Scenario: 声明加回归测试但该轮 diff 未动测试文件

- **WHEN** 某 fix 轮 RESULT 声明 `regressions_added=[X]`，但该轮 commit range 的 diff 未触及任何测试文件
- **THEN** 该条 verdict=warn（⚠）

#### Scenario: categories_scanned 覆盖实际出现 category

- **WHEN** 自报 `categories_scanned` 覆盖了该 change `categories_seen` 的全部项
- **THEN** 该条 verdict=ok（✓）

#### Scenario: 缺数据不误报

- **WHEN** coder 未提供某项自报，或对应 commit range 不可得
- **THEN** 对应核验条目 verdict=unverifiable，MUST NOT 记为 warn

#### Scenario: verdict 不再产生 unsubstantiated

- **WHEN** 某 category 曾在第 N 轮 `fix-rN` 的自报 `categories_scanned` 中被列出，且在其后时序上晚于 `fix-rN` 的某轮 `review-rM`（M ≥ N）中再次以 blocking 身份出现
- **THEN** 该项事实不再被现场重算或检测，`categories_scanned` 这条核验的 verdict 仍只在 `ok`/`warn`/`unverifiable` 三态中取值（依据集合层面的覆盖度判定），系统 MUST NOT 产生 `unsubstantiated` 判定，报告 MUST NOT 呈现任何"复现信号"列表
