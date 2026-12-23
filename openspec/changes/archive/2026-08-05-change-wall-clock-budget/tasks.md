## 0. 落点清单（确定性枚举）

以下命令在仓库根（`<worktree-root>`）执行。

```
$ rg -n "_total_duration_ms" --type py
```
匹配 8 处：`state.py:204`（定义，本 change 提升为公开 `total_duration_ms`）、`state.py:282`（唯一内部调用点，需同步改名）、`spec_report.py:93`（独立同构实现，本 change 明确不动，见 design D2）、`spec_report.py:389`（其调用点，不动）、`tests/test_spec_report.py:119/121`（既有测试，不动）。另有 `summary.py:23/73/184` 的 `_total_duration_ms_from_state`——**不是同一逻辑**（该函数算的是整个 run 的 `started_at`→`last_updated_at` 挂钟差，不是对某 change 的 `phases` 求和），本 change 不涉及，仅在此记录以避免误判为第三处重复实现。

```
$ rg -n "recurred_categories\(|recurred_category_names\(" --type py
```
匹配 14 处：定义 2 处（`trend.py:98/124`）；消费点 4 处（`agent.py:244`、`coder.py:434`、`pipeline.py:430/434`、`spec_report.py:237`——共 5 处，含 pipeline.py 内两次调用）；测试 8 处（`tests/test_trend.py` 多处）。本 change 全部删除或改写，见任务 1-6。

```
$ rg -n "category_recurrence_after_sweep_claim" --type py
```
匹配 2 处：`telemetry.py:137`（`EMIT_FIELD_CONTRACT` 登记，删除）、`telemetry.py:1173`（`emit_category_recurrence` 内 `kind` 字面量，随函数一并删除）。

```
$ rg -n "emit_category_recurrence" --type py
```
匹配 3 处：`telemetry.py:1153`（定义，删除）、`pipeline.py:475`（唯一调用点，删除）、`tests/test_pipeline.py:2057`（既有测试引用，需同步移除/改写）。

```
$ rg -n "kapi implement run|kapi review run|kapi fix run|kapi archive run" plugins/kapi/commands/kapi-run.md
```
匹配的可执行调用点（不含纯文字说明行）：`243`（`kapi implement run --seq $SEQ`，3a 段首）、`331`（`kapi review run --seq $SEQ --round 0`，3b 段首，进入 review-r0 前）、`355`（`kapi fix run --seq $SEQ --round $N`，3b 循环体顶部）、`439`（`kapi review run --seq $SEQ --round $N`，循环体内后续 review）、`462`（`kapi archive run --seq $SEQ`，3c 段首）、`502`（force-archive 兜底路径的二次 `kapi archive run`）。**round-1 spec-fix 修正（F1）**：上一轮只在 `243`/`331`/`355`/`462` 四处插入、刻意跳过 `439`/`502`，语义评审指出这与 spec Requirement（"下一个尚未开始的 phase MUST NOT 被启动"，未限定粒度）矛盾。本轮改为在**全部 6 处**（`243`/`331`/`355`/`439`/`462`/`502`）之前插入 `kapi phase budget-check` 调用（design D4），不留跳过点。

```
$ rg -n "VALID_TRIGGERS = \{|^RETRY_TRIGGERS|^SYSTEMIC_" src/kapi/auto_decide.py
```
确认 `VALID_TRIGGERS`（22-32 行）、`RETRY_TRIGGERS`（38-43 行）两个集合定义位置；`budget-exhausted` 与 `budget-check-failed`（round-1 spec-fix 新增，修复 F2）均只加入前者，不加入后者（不给 retry 机会，design D5/D9）。`budget-check-failed` **不**比照 `budget-exhausted`/`merge-evicted`/`archive-failed` 在 `_decide()` 中前置排除系统性检测——它是基础设施异常，走默认路径参与 `_is_systemic_block`（design D9）。

## 1. 配置：`CoderConfig.wall_clock_budget_hours`

- [x] 1.1 新增失败测试（`tests/test_config.py`）：`load_config` 在无 `[coder].wall_clock_budget_hours` 配置时，`cfg.coder.wall_clock_budget_hours == 8.0`
- [x] 1.2 新增失败测试：`[coder]` 节显式配置 `wall_clock_budget_hours = 4` 时，`cfg.coder.wall_clock_budget_hours == 4`（int 输入合法）
- [x] 1.3 新增失败测试：`wall_clock_budget_hours = 0` / 负数 / 字符串 / `true`（bool 陷阱，同 `category_streak_threshold` 校验范式）均触发 `ConfigError`，不静默回退默认值
- [x] 1.4 落地 `CoderConfig.wall_clock_budget_hours: float = 8.0` 字段与 `__post_init__` 校验（design D1）
- [x] 1.5 落地 `load_config` 的 TOML 解析块：`coder_raw.get("wall_clock_budget_hours", 8.0)` 传入 dataclass 构造
- [x] 1.6 运行 `tests/test_config.py` 全量确认通过

## 2. `state.py::total_duration_ms`：私有函数提升为公开 API（D2）

- [x] 2.1 新增失败测试（`tests/test_state.py`）：`state.total_duration_ms({...})`（无前导下划线）可从模块外部直接调用，行为与原 `_total_duration_ms` 逐字一致
- [x] 2.2 落地：`state.py:204` 函数改名去掉前导下划线；`state.py:282` 唯一内部调用点同步改名
- [x] 2.3 确认 `spec_report.py::_total_duration_ms`（93 行）**不改动**（design D2：不做无关重构，保留独立实现）
- [x] 2.4 运行 `tests/test_state.py` 全量 + `rg -n "_total_duration_ms\b" src/kapi/state.py`（确认无残留下划线版本调用）

## 3. 新增 `kapi phase budget-check --seq N --phase <name>`（D3）

- [x] 3.1 新增失败测试（`tests/test_events.py` 或等价文件）：`budget_check` 对一个累计 `duration_ms` 求和后小于预算的 change → `exceeded=false`，不 emit `phase.budget_exceeded`
- [x] 3.2 新增失败测试：累计求和后大于等于预算 → `exceeded=true`，且 emit 一条 `phase.budget_exceeded` 事件（`monkeypatch` 捕获）
- [x] 3.3 新增失败测试：`--phase` 取值不满足 `implement|archive|review-rN|fix-rN` 正则 → 报错，不产生任何判定结果（复用既有 `_validate_phase`，D3 已论证这天然编码 D1 的范围限定）
- [x] 3.4 新增失败测试：`--seq` 越界 / state 文件不存在 → 复用既有 `seq_out_of_range`/`state_not_found` 错误约定（同 `agent.py::timeout_budget` 的错误处理形态）
- [x] 3.5 新增失败测试：`--phase` 参数值只影响 reason/telemetry 上下文文案，不参与累计值计算——同一 change 传不同 `--phase` 得到相同的 `cumulative_ms`/`exceeded`
- [x] 3.6 落地 `events.py::budget_check(args)`（design D3），读 `progress[seq-1].phases`，调用 `_state.total_duration_ms`，比较 `load_config(...).coder.wall_clock_budget_hours * 3600 * 1000`
- [x] 3.7 `cli.py` 注册 `phase budget-check` 子命令（`--seq`/`--phase` 必填），`handler=_make_handler("events", "budget_check")`
- [x] 3.8 运行新增测试文件全量确认通过
- [x] 3.9（round-1 spec-fix 新增，修复 F2）新增失败测试：`state_not_found`（state 文件不存在/不可读）与 `seq_out_of_range`（`--seq` 越界）两种既有错误路径下，`budget_check` 的输出/exit code 使调用方无法把结果误判为 `exceeded=false`（即不产出一个"看起来合法但字段缺失"的 `{ok:true, exceeded:...}` 响应）
- [x] 3.10（round-1 spec-fix 新增，修复 F2）新增失败测试：`load_config` 因 `wall_clock_budget_hours` 非法值抛出 `ConfigError` 时，`budget_check` 让该异常正常向上传播（不吞掉、不静默回落默认值、不产出任何判定结果），退出码非 0
- [x] 3.11（round-1 spec-fix 新增，修复 F2）人工核对/新增失败测试：`budget_check` 的 JSON 输出恒含 `.ok` 字段且 `.exceeded` 字段类型恒为 boolean（成功路径下），使 D9 的调用方三层校验（exit code / `.ok` / `.exceeded` 类型）在正常路径下必然通过、不误伤
- [x] 3.12（round-2 spec-fix 新增，修复 F3）新增失败测试：`phases` 中存在不属于 `implement|archive|review-rN|fix-rN` 四类范围的键（如伪造的 spec 侧 phase 名）时，`_scoped_valid_phases`/`budget_check` 不因其存在而报错，且其 `duration_ms` 不计入 `cumulative_ms`（即使该值本身合法且很大）
- [x] 3.13（round-2 spec-fix 新增；round-4 spec-fix 明确终态集合，修复 F3）**终态集合 MUST 唯一定义为 `{"done", "failed"}`，在途集合为其补集（即非 `done` 且非 `failed` 的一切取值，含 `status` 缺失）**——`_scoped_valid_phases` 的 `status_done`/`status` 判定 MUST 以此为唯一依据，不得只用 `status == "done"` 近似"已结束"。新增失败测试：范围内某已标记 `status=done` 的 phase 缺少 `duration_ms` 字段时，`budget_check` 抛出 `BudgetCheckDataError`（退出码非 0），不产出任何 `{ok:true,...}` 判定结果
- [x] 3.13b（round-4 spec-fix 新增，修复 F3：`status=failed` 与 `status=done` 同属终态，此前只有 3.13 覆盖 `done`，未覆盖 `failed`，语义评审指出合理实现可能因此把损坏的 `failed` 记录误当在途记录放行）新增失败测试：范围内某已标记 `status=failed` 的 phase 缺少 `duration_ms` 字段时，`budget_check` 同样抛出 `BudgetCheckDataError`（与 3.13 的 `status=done` 场景同构、同等严格，不因终态类型不同而有差异对待）
- [x] 3.14（round-2 spec-fix 新增；round-4 spec-fix 收紧"未完成"定义，修复 F3）新增失败测试：范围内某 phase 的 `duration_ms` 为字符串/布尔/负数时（无论其 `status` 是 `done` 还是 `failed`），`budget_check` 同样抛出 `BudgetCheckDataError`；只有 `status` 严格属于在途集合（即既非 `"done"` 也非 `"failed"`，含 `status` 字段缺失的情形）的 phase，其 `duration_ms` 为 `None` 时才不视为异常（正常在途状态，不抛错）——`status=failed` 且 `duration_ms=None` MUST 抛错，不得被当作"未完成"放行（与 3.13b 是同一约束的互补验证角度）
- [x] 3.15（round-2 spec-fix 新增，修复 F3）新增失败测试：范围内全部 phase 均合法但为空（如 implement 首次查询前）时，`cumulative_ms == 0`，不误判为异常
- [x] 3.16（round-3 spec-fix 新增，修复 F1）新增失败测试：`_scoped_valid_phases` 对某 phase 名同时具有 `duration_ms` 与 `prior_attempts_duration_ms` 的记录，返回的合并贡献值等于两者之和（验证 D10 合并求和逻辑接入 budget-check 读取侧）
- [x] 3.17（round-3 spec-fix 新增，修复 F1）新增失败测试：`prior_attempts_duration_ms` 为负数/字符串/布尔时，`budget_check` 抛出 `BudgetCheckDataError`（与 `duration_ms` 非法校验同构，同样 fail-closed）
- [x] 3.18（round-3 spec-fix 新增，修复 F1）新增失败测试：某 change 的 implement phase 曾因超时重派两次（模拟 `attempt=2`、`prior_attempts_duration_ms=<第一次时长>`、当前 `duration_ms=<第二次时长>`），`kapi phase budget-check` 返回的 `cumulative_ms` 等于两次时长之和，而非仅第二次

## 2b.（round-3 spec-fix 新增，修复 F1）`_do_phase_enter`：同名 phase 重复尝试的持久化契约（D10）

- [x] 2b.1 新增失败测试（`tests/test_pipeline.py`）：某 phase 名首次进入时，`phases[phase]["attempt"] == 1` 且 `phases[phase]["prior_attempts_duration_ms"] == 0`
- [x] 2b.2 新增失败测试：某 phase 名第一次尝试以 `status=failed` 结束（有 `duration_ms`）后被重新进入（同名再次 `_do_phase_enter`），新记录 `attempt == 2` 且 `prior_attempts_duration_ms` 等于第一次尝试的 `duration_ms`
- [x] 2b.3 新增失败测试：连续三次进入同名 phase（前两次均已结束），第三次记录的 `prior_attempts_duration_ms` 等于前两次 `duration_ms` 之和（验证滚存逐次累加，不只保留最近一次）
- [x] 2b.4（round-4 spec-fix 更正，修复 F2：原表述"新记录按 prior_attempts_duration_ms=0 处理"与 D10 代码实际行为矛盾——旧记录自身的 `duration_ms` 仍必须被滚入，不能整体归零）新增失败测试：历史记录（无 `attempt`/`prior_attempts_duration_ms` 字段，模拟本 change 上线前落盘的旧数据，但已有 `duration_ms`）被重新进入时，新记录 `attempt == 2` 且 `prior_attempts_duration_ms` 等于旧记录的 `duration_ms`（旧记录缺失的 `prior_attempts_duration_ms` 字段本身按 0 处理，即"此前无更早滚存"，但旧记录**这一次**已经产生的 `duration_ms` 仍必须被滚入新记录，不得丢弃）；本保证从本 change 启用后前瞻生效——升级前已经被覆盖、且本身就不可恢复的更早尝试（即再往前一层、已经不在任何现存记录里的尝试）不在保证范围内
- [x] 2b.4b（round-4 spec-fix 新增，修复 F2）新增失败测试：历史记录（无 `attempt`/`prior_attempts_duration_ms` 字段，且本身也没有 `duration_ms`，即模拟一个从未真正结束过的旧格式在途记录）被重新进入时，新记录 `prior_attempts_duration_ms == 0`（没有可滚存的已结束时长，这才是"归零"合法适用的唯一情形，与 2b.4 的"已结束旧记录必须滚入"场景区分开）
- [x] 2b.5 落地 `pipeline.py::_do_phase_enter` 滚存逻辑（design D10）
- [x] 2b.6 运行 `tests/test_pipeline.py` 全量确认通过

## 4. 可观察性：`phase.budget_exceeded` telemetry 事件 + `_CAGE_DEFS` 登记（D6）

- [x] 4.1 新增失败测试（`tests/test_telemetry.py`）：`emit_budget_exceeded(...)` 产出的事件含 `EMIT_FIELD_CONTRACT["phase.budget_exceeded"]` 要求的全部字段
- [x] 4.2 新增失败测试：`tests/test_structural_invariants.py` 覆盖的 AST 扫描能在 `events.py`（或落地模块）找到 `emit_event(...)` 调用点并与新登记的字段契约比对通过
- [x] 4.3 落地 `EMIT_FIELD_CONTRACT["phase.budget_exceeded"]` 与 `emit_budget_exceeded(...)`（telemetry.py，design D6）
- [x] 4.4 落地 `_CAGE_DEFS` 新增三条：`budget-exhausted`（kind=`auto_decide.decision`）、`wall-clock-budget-exceeded`（kind=`phase.budget_exceeded`）、`budget-check-failed`（kind=`auto_decide.decision`，round-1 spec-fix 新增，修复 F2）
- [x] 4.5 新增失败测试（`tests/test_telemetry.py` 或 cage 专属测试）：`kapi telemetry cages` 输出正确统计上述三条笼子（分别 0 触发与有触发两种场景），并确认 `budget-check-failed` 与 `budget-exhausted` 的计数互不污染（同一批 progress 数据里两者各自独立计数）
- [x] 4.6 运行 `tests/test_telemetry*.py` 全量确认通过

## 4b.（round-3 spec-fix 新增，修复 F2）`_do_phase_exit`：结算观测（D11）

- [x] 4b.1 `EMIT_FIELD_CONTRACT["phase.budget_exceeded"]` 新增 `checkpoint` 字段（design D6/D11 更新）；`events.py::budget_check()` 既有 `emit_budget_exceeded(...)` 调用点补上 `checkpoint="phase-start-gate"` 字面量
- [x] 4b.2 新增失败测试（`tests/test_telemetry.py`）：`emit_budget_exceeded(...)` 要求 `checkpoint` 为 `EMIT_FIELD_CONTRACT` 声明的必需字段之一，缺失时结构不变量测试报错
- [x] 4b.3 新增失败测试（`tests/test_pipeline.py`）：`_do_phase_exit(..., status="done")` 在累计已超限时触发一次 `emit_budget_exceeded(..., checkpoint="phase-exit-settlement")` 调用（`monkeypatch` 捕获），且不调用任何 `auto_decide`/`state.set_progress` 相关函数
- [x] 4b.4 新增失败测试：`_do_phase_exit(..., status="failed")` 同样触发结算观测（验证覆盖失败收敛路径，不只是成功路径）
- [x] 4b.5 新增失败测试：结算观测内部查询失败（如 `load_config` 抛 `ConfigError`、或 `BudgetCheckDataError`）时，`_do_phase_exit` 本身仍正常返回既有返回值（`duration_ms` 等），不因观测失败而抛出异常或改变返回体
- [x] 4b.6 新增失败测试：累计未超限时，`_do_phase_exit` 不触发任何 `phase.budget_exceeded` emit
- [x] 4b.7（round-4 spec-fix 更新，修复 F8：原 `try/except Exception: pass` 裸吞异常改为调用 `_run_budget_settlement_observation_safely`，见 4c 节）落地 `pipeline.py::_emit_budget_settlement_observation` 与 `_do_phase_exit` 内对 `_run_budget_settlement_observation_safely` 的调用（design D11/D13）
- [x] 4b.8 运行 `tests/test_pipeline.py`/`tests/test_telemetry*.py` 全量确认通过
- [x] 4b.9 人工核对：`plugins/kapi/commands/kapi-run.md` 本轮**不需要任何改动**即可满足 F2/F8（结算观测完全落在 `_do_phase_exit` 内部，design D11/D13 已论证），确认既有 6 处门禁调用点（D4）保持不变

## 4c.（round-4 spec-fix 新增，修复 F8）结算检查自身失败时的可观察性（D13）

- [x] 4c.1 新增失败测试（`tests/test_telemetry.py`）：`emit_budget_settlement_check_failed(...)` 产出的事件含 `EMIT_FIELD_CONTRACT["phase.budget_settlement_check_failed"]` 要求的全部字段（`proj_key`/`canonical_proj_key`/`run_ts`/`change_seq`/`change_id`/`phase`/`error`）
- [x] 4c.2 落地 `EMIT_FIELD_CONTRACT["phase.budget_settlement_check_failed"]` 与 `telemetry.py::emit_budget_settlement_check_failed(...)`（design D13）
- [x] 4c.3 落地 `_CAGE_DEFS` 新增第四条：`budget-settlement-check-failed`（kind=`phase.budget_settlement_check_failed`）
- [x] 4c.4 落地 `pipeline.py::_run_budget_settlement_observation_safely(p, seq, phase, change_id)`（design D13）：内层 `try/except` 调用 `_emit_budget_settlement_observation`，捕获异常后调用 `emit_budget_settlement_check_failed(..., error=type(exc).__name__)`；外层再包一层 `try/except Exception: pass`，确保"留痕本身失败"也不传播
- [x] 4c.5 新增失败测试（`tests/test_pipeline.py`）：`_emit_budget_settlement_observation` 内部抛出异常（如 `monkeypatch` 让 `load_config` 抛 `ConfigError`）时，`_run_budget_settlement_observation_safely` 调用 `emit_budget_settlement_check_failed(...)` 恰好一次，且不向调用方传播任何异常
- [x] 4c.6 新增失败测试：`_do_phase_exit` 在结算观测失败时仍正常返回既有返回值（`duration_ms` 等），不因结算检查失败或其留痕调用失败而抛出异常或改变返回体（覆盖"留痕本身也失败"的双重失败场景，如 `emit_budget_settlement_check_failed` 本身也抛异常）
- [x] 4c.7 新增失败测试：结算观测成功（无论超限与否）时，`emit_budget_settlement_check_failed` 不被调用（正常路径与失败留痕路径互斥）
- [x] 4c.8 新增失败测试（`tests/test_telemetry.py` 或 cage 专属测试）：`kapi telemetry cages` 正确统计 `budget-settlement-check-failed` 笼子，且与 `wall-clock-budget-exceeded`/`budget-check-failed`/`budget-exhausted` 三者互不污染（同一批数据里四者各自独立计数）
- [x] 4c.9 运行 `tests/test_pipeline.py`/`tests/test_telemetry*.py` 全量确认通过

## 5. `auto_decide.py`：新增 `budget-exhausted` trigger（D5）

- [x] 5.1 新增失败测试（`tests/test_auto_decide.py`）：`_decide(entry, "budget-exhausted", progress=[...大量 budget-exhausted 记录...])` 恒返回 `action=skip, set_status=skipped-auto, skipped_reason=budget-exhausted`，即使 progress 中已有 ≥3 条连续 `budget-exhausted` 记录（验证不触发系统性 abort，D4）
- [x] 5.2 新增失败测试：`budget-exhausted` 不消费/不递增任何 `auto_retry_<trigger>` 计数字段（无 retry 语义）
- [x] 5.3 落地 `VALID_TRIGGERS` 新增 `"budget-exhausted"`；`_decide()` 新增前置分支（位置与 `merge-evicted` 分支同构，位于系统性检测判断之前 `return`）
- [x] 5.4 新增失败测试（`tests/test_auto_decide_trigger_contract.py` 覆盖范围内，或确认既有守卫测试自动覆盖）：`plugins/kapi/commands/kapi-run.md` 中出现的 `budget-exhausted` 字面值与 `VALID_TRIGGERS` 保持一致（drift 检测）
- [x] 5.5 运行 `tests/test_auto_decide*.py` 全量确认通过

## 5b.（round-1 spec-fix 新增，修复 F2）`auto_decide.py`：新增 `budget-check-failed` trigger（D9）

- [x] 5b.1 新增失败测试（`tests/test_auto_decide.py`）：`_decide(entry, "budget-check-failed", progress=[...])` 返回 `action=skip, set_status=skipped-auto, skipped_reason=budget-check-failed, reason=budget-check-query-failed`
- [x] 5b.2 新增失败测试：`budget-check-failed` **不**放入 `RETRY_TRIGGERS`，无 `continue-retry` 语义（不消费/不递增 `auto_retry_<trigger>` 计数字段）
- [x] 5b.3 新增失败测试：`_decide(entry, "budget-check-failed", progress=[...≥3 条连续 budget-check-failed 记录...])` 命中 `_is_systemic_block` 时返回 `action=abort`——验证 `budget-check-failed` **不**比照 `budget-exhausted`/`merge-evicted`/`archive-failed` 被排除在系统性检测之外（design D9，区别于 5.1 的验证方向）
- [x] 5b.4 落地 `VALID_TRIGGERS` 新增 `"budget-check-failed"`；`_decide()` 新增分支，直接落入既有"软失败 trigger 走 retry_key 逻辑"之前的专属处理（不加入 merge-evicted/archive-failed 式的系统性检测前置排除列表，走默认路径）
- [x] 5b.5 新增失败测试（`tests/test_auto_decide_trigger_contract.py` 覆盖范围内）：`plugins/kapi/commands/kapi-run.md` 中出现的 `budget-check-failed` 字面值与 `VALID_TRIGGERS` 保持一致
- [x] 5b.6 运行 `tests/test_auto_decide*.py` 全量确认通过

## 5c.（round-3 spec-fix 新增，修复 F3）`_is_systemic_block`：占比规则排除 budget-exhausted（D12）

- [x] 5c.1 新增失败测试（`tests/test_auto_decide.py`）：progress 中存在 3 条 `status=skipped-auto, skipped_reason=budget-exhausted` 记录、总 progress 长度为 3（即 100% 均为预算跳过）时，某无关 trigger（如 `implementer-failed`）调用 `_decide()` 不因规则 2 判定为系统性阻塞（`total` 排除后为 0，规则 2 直接 False）
- [x] 5c.2 新增失败测试：progress 中存在 3 条 `budget-exhausted` 跳过 + 1 条其它原因的 `skipped-auto`（如 `implementer-failed` 耗尽后被 skip），该 1 条在排除预算跳过后不满足 `SYSTEMIC_SKIP_MIN`（默认 3），不触发系统性阻塞
- [x] 5c.3 新增失败测试：progress 中存在 3 条与预算无关的真实 `skipped-auto`（非 budget-exhausted）且总数满足占比阈值时，规则 2 仍正确判定系统性阻塞（回归防护：确认排除逻辑不误伤真实失败场景）
- [x] 5c.4 新增失败测试：`skipped_reason=budget-check-failed` 的记录 **不** 被规则 2 排除，正常计入分子分母（与 D9 既有区分一致，回归防护防止误把两类 trigger 混同排除）
- [x] 5c.5 落地 `auto_decide.py::_is_systemic_block` 规则 2 的排除逻辑（design D12）
- [x] 5c.6 运行 `tests/test_auto_decide*.py` 全量确认通过

## 6. `kapi-run.md`：6 处调用点 + 3d 表新增两行 + 交互档专属分支（D4/D7/D9，round-1 spec-fix 扩大覆盖修复 F1/F2）

- [x] 6.1 在 `243`/`331`/`355`/`439`/`462`/`502` **六**行（任务 0 已确定性枚举，`439`/`502` 为 round-1 spec-fix 新增，修复 F1）之前插入 `kapi phase budget-check --seq $SEQ --phase <即将进入的 phase 名>` 调用，先做 fail-closed 三层校验（exit code / `.ok` / `.exceeded` 类型），再判断 `.exceeded`（design D4 最新示例代码，修复 F2）
- [x] 6.2 3d 决策表新增两行：`累计墙钟预算超限（下一 phase 前）` → `budget-exhausted`；`累计墙钟预算门禁查询失败（下一 phase 前）` → `budget-check-failed`（round-1 spec-fix 新增）
- [x] 6.3 3d 小节新增说明：`budget-exhausted` 与 `budget-check-failed` 是唯二不遵循标准双档分叉（交互档不经 `AskUserQuestion`）的触发场景；交互档下 `budget-exhausted` 落 `--reason budget-exhausted-<phase>`（design D7），`budget-check-failed` 落 `--reason budget-check-query-failed-<phase>`（design D9），两者前缀严格区分
- [x] 6.4 确认 `243` 行插入点前不存在需要额外处理的边界条件（implement 是首个 phase，`cumulative_ms` 恒为 0，见 design D4 第 1 点）——仅需保持结构一致，无需特殊分支
- [x] 6.5（round-1 spec-fix 新增，修复 F1）确认 `439` 插入点（循环体内 fix-rN 之后紧随的 review-rN 之前）与 `502` 插入点（3d force-archive 分支内的二次 `kapi archive run` 之前）均正确插入且不与既有 `FIX_EXHAUSTED`/`break`/`continue` 控制流冲突：`439` 处若 `.exceeded=true` 或查询失败需 `break` 出 while 循环并转 3d 语义（同 `FIX_EXHAUSTED=true` 的既有收敛路径）；`502` 处若判定不放行，则不再执行 `ARCH2=$(kapi archive run ...)`，直接按 budget 分支的 skip/needs-user-decision 语义收敛，不落入既有的 `archive-failed` 二次决策分支
- [x] 6.6 人工核对（无自动化测试覆盖 `.md` 编排文档本身）：六处插入点的 bash 伪代码语法与既有 3a/3b/3c/3d 段风格一致（`jq -r` 取字段、`.ok` 优先校验模式）

## 7. 拆除 `category_recurrence_after_sweep_claim`：`trend.py` 核心函数删除（D8）

- [x] 7.1 删除失败测试预期：`tests/test_trend.py` 中 `test_recurred_categories_*`（162-233 行区间，任务 0 已枚举）全部移除；确认 `category_streaks` 相关测试（未在此区间）不受影响、保持通过
- [x] 7.2 落地删除 `trend.py::recurred_categories()`（98-121 行）、`recurred_category_names()`（124-126 行）、`_fix_scanned_ordered()`（59-71 行）、`_parse_scanned_csv()`（33-44 行）
- [x] 7.3 确认 `category_streaks()`（75-93 行）与 `_review_rounds_ordered()`（46-57 行）不动，运行 `tests/test_trend.py` 剩余用例全绿

## 8. 拆除消费链路：`coder.py` / `agent.py` / `templates.py`（D8）

- [x] 8.1 落地删除 `coder.py:434`（`recurred = _trend.recurred_category_names(phases)`）与其 `render_fixer(...)` 调用中的 `recurred_categories=recurred` 关键字参数
- [x] 8.2 落地删除 `agent.py:244`（同上，独立调用点）与其 `render_fixer(...)` 调用中的 `recurred_categories=recurred` 参数
- [x] 8.3 新增失败测试（`tests/test_templates.py`）：`render_fixer(...)` 不再接受 `recurred_categories` 形参（签名回归防护，验证已移除而非仅置空）
- [x] 8.4 落地 `templates.py::render_fixer()` 移除 `recurred_categories` 形参；`_render_escalation_section()` 移除 `recurred` 形参与"复现/未被证实"文案分支；`escalated` 改为纯 `{c for c, n in streaks.items() if n >= threshold}`
- [x] 8.5 新增失败测试：某 category 仅达到 streak 阈值（不涉及复现概念）时仍正确触发强制穷举格式（既有行为回归防护）
- [x] 8.6 运行 `tests/test_templates.py`/`tests/test_coder.py`/`tests/test_agent.py` 全量，逐一复核既有测试中传入 `recurred_categories=[]` 等参数的调用点（任务 0 已枚举 `tests/test_templates.py:149/158/167/181/192`），同步移除该参数

## 9. 拆除消费链路：`pipeline.py` review phase-exit（D8）

- [x] 9.1 新增失败测试（`tests/test_pipeline.py`）：`_do_review_phase_exit_and_trend(...)` 不再调用 `_telemetry.emit_category_recurrence`（`monkeypatch` 断言未被调用，替换既有对该函数被调用的正向断言）
- [x] 9.2 落地删除 `pipeline.py` 427-483 行区间的 `recurred_before`/`recurred_after`/`captured["new_recurrences"]` 计算与其后的 emit 循环；确认 `duration_ms`/`blocking_trend`/`categories_seen`/events.jsonl 追加逻辑不受影响
- [x] 9.3 运行 `tests/test_pipeline.py` 全量，复核 `2057`/`2150`/`2153` 行（任务 0 已枚举）既有断言，按删除后的新行为调整（`recurred_categories` 相关断言天然恒真，可简化或移除）

## 10. 拆除消费链路：`telemetry.py::emit_category_recurrence` + 契约登记（D8）

- [x] 10.1 新增失败测试：`EMIT_FIELD_CONTRACT` 不再含 `"category_recurrence_after_sweep_claim"` 键
- [x] 10.2 落地删除 `telemetry.py:137-140`（`EMIT_FIELD_CONTRACT` 条目）与 `telemetry.py:1153-1181`（`emit_category_recurrence` 函数定义）
- [x] 10.3 运行 `tests/test_telemetry*.py` 全量，确认结构不变量测试（AST 扫描）不再期望该 kind

## 11. 拆除消费链路：`spec_report.py` 的 `unsubstantiated` verdict（D8）

- [x] 11.1 新增失败测试（`tests/test_spec_report.py`）：`_verify_categories_scanned(entry)` 对一个"存在历史复现证据"形态的 `entry`（若测试仍需构造该形态验证不再触发）返回结果中 `verdict` 只可能是 `ok`/`warn`/`unverifiable` 之一，不再出现 `unsubstantiated`，也不再含 `recurred` 键
- [x] 11.2 新增失败测试：`_aggregate_self_report_verdict(...)` 在任意输入下不再返回 `"unsubstantiated"`（穷举 `regressions`/`categories` 的 verdict 组合，确认优先级退化为 `warn > unverifiable > ok`）
- [x] 11.3 落地删除 `_verify_categories_scanned()` 内 `recurred = _trend.recurred_categories(...)` 与 `if recurred:` 分支（226-269 行区间）；删除 `_aggregate_self_report_verdict()` 内 `if "unsubstantiated" in verdicts:` 分支（271-278 行区间）；删除 markdown 渲染中 `for rec in cs.get("recurred") or []:` 循环（约 494 行）
- [x] 11.4 运行 `tests/test_spec_report.py` 全量确认通过，人工核对不再有测试期望 `unsubstantiated` verdict 出现

## 12. spec delta：`wall-clock-budget-gate`（新能力） + `coder-category-streak-sweep`（修订） + `spec-report`（修订）

- [x] 12.1 撰写 `openspec/changes/change-wall-clock-budget/specs/wall-clock-budget-gate/spec.md`（`## ADDED Requirements`）——**已在 spec write 轮完成，round-1 spec-fix 补充"门禁查询失败时 fail-closed"Requirement，round-2 spec-fix 补充范围外 phase 键过滤 Scenario、duration_ms 异常 Scenario、查询失败与系统性阻塞检测交互的 Scenario（修复 F2/F3），round-3 spec-fix 新增"同名 phase 重复尝试各自计入累计"Requirement（修复 F1）、"预算耗尽必须可观察"Requirement 补充结算观测条款与 archive 跨线两个 Scenario（修复 F2）、"预算耗尽不计入跨 change 系统性阻塞判定"Requirement 明确排除适用于全部检测维度并补占比 Scenario（修复 F3），round-4 spec-fix 在"预算耗尽必须可观察"Requirement 补充"结算检查自身失败时仍留下可查记录（不完全静默，但不阻断/不触发收敛）"条款与对应 Scenario（修复 F8），round-5 spec-fix 把"预算耗尽必须可观察"Requirement 重写为 telemetry 通道（无条件）与 state 收敛性 reason 字段（仅门禁实际阻止推进时写入）两条职责分离的通道，并把结算检查失败的留痕义务改为 best-effort、新增双重失败 Scenario（修复 F1/F2）——均已在本轮完成**
- [x] 12.2 撰写 `openspec/changes/change-wall-clock-budget/specs/coder-category-streak-sweep/spec.md`（`## MODIFIED Requirements` 1 条 + `## REMOVED Requirements` 2 条）——**已在 spec write 轮完成**
- [x] 12.3（round-2 spec-fix 新增，修复 F1）撰写 `openspec/changes/change-wall-clock-budget/specs/spec-report/spec.md`（`## MODIFIED Requirements`，收窄"自报核验（确定性）"Requirement 的 `categories_scanned` verdict 取值域为 `ok`/`warn`/`unverifiable`，移除 `unsubstantiated` 现场重算分支及其 Scenario）；`proposal.md` 的 `Modified Capabilities` 同步新增 `spec-report` 一条
- [x] 12.4 运行 `openspec validate change-wall-clock-budget --type change --strict`，确认新增/修订 capability（含新增的 `spec-report` MODIFIED delta）均被正确识别、无重复/矛盾 Requirement 校验错误

## 13. 收尾

- [x] 13.1 运行 `openspec validate change-wall-clock-budget --type change --strict`，修复全部报错直至通过
- [x] 13.2 运行 `uv run pytest tests/test_config.py tests/test_state.py tests/test_events.py tests/test_telemetry.py tests/test_auto_decide.py tests/test_auto_decide_trigger_contract.py tests/test_trend.py tests/test_templates.py tests/test_coder.py tests/test_agent.py tests/test_pipeline.py tests/test_spec_report.py -v`，确认全绿
- [x] 13.3 运行 `uv run pytest -q` 全量测试，确认零回归
- [x] 13.4 `rg -n "recurred_categories|recurred_category_names|category_recurrence_after_sweep_claim|emit_category_recurrence"` 全仓扫描，确认零残留（除本 change 自身的 openspec 文档引用）
- [x] 13.5 确认改动范围仅限本 tasks.md 列出的 `src/kapi/*.py`、对应 `tests/test_*.py`、`plugins/kapi/commands/kapi-run.md`（`git status`/`git diff --stat` 自检），未触及 `src/kapi/agent.py` 的 `timeout_budget`/`record_timeout` 函数体本身（只在 D8 涉及的 fixer prompt 渲染调用点做了参数删减）、未新增任何 CLI 参数、未写入 `openspec/project.md`
- [x] 13.6（round-3 spec-fix 新增，修复 F1/F2/F3）确认 `plugins/kapi/commands/kapi-run.md` 相对 round-2 spec-fix 交付版本**无新增改动**（D11 已论证结算观测完全落在 `_do_phase_exit` 内部、不需要编排文档改动）；`_do_phase_enter`/`_do_phase_exit`/`_is_systemic_block` 三处内部改动（D10/D11/D12）均未新增 CLI 参数、未与 `src/kapi/agent.py` 的单次 agent timeout-budget 耦合、未新建任何 spec 侧 phase 计时落点
- [x] 13.7（round-4 spec-fix 新增，修复 F8）确认 `plugins/kapi/commands/kapi-run.md` 相对 round-3 spec-fix 交付版本**无新增改动**（D13 的 `_run_budget_settlement_observation_safely`/`emit_budget_settlement_check_failed` 完全落在 `pipeline.py`/`telemetry.py` 内部，同 D11 论证）；确认新增的 `phase.budget_settlement_check_failed` telemetry kind 与 `budget-settlement-check-failed` 笼子未引入任何 CLI 参数、未与 `src/kapi/agent.py` 耦合、未新建 spec 侧 phase 计时落点
