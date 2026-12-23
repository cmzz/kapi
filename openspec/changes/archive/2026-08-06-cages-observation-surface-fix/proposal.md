# cages-observation-surface-fix

## Why

`src/kapi/telemetry.py::_CAGE_DEFS` 中 9 根笼子的 `kind` 挂在 `auto_decide.decision` 上，只统计 `--auto` 决策路径（跨 409 run 约 59 条事件），而同期 `phase.exit` 有 1517 条——真实触发过的笼子被系统性报成零，进而被 `kapi telemetry cages` 的 `deletion_candidates` 推荐删除。对照组 `verify-tests-rerun` 早已挂在 `phase.exit` + `outcome_reason` 上，计数 158 与真实完全吻合，证明"换观测面"这条路是可行的。

实测两个具体伤害：`summary-missing` 真实触发 18 次报 0；`commit-not-found` 真实触发 4 次报 0——而后者守的正是"coder 编造 commit hash"的复发模式（见记忆 `feedback_coder_fabricates_commit_hash`），此刻正被列为删除候选。这不是无害的统计噪声，是仪表失真在向人/`--auto` 决策者推荐删掉一根真正在守故障的笼子。

盘问（`pattern-interrogation.md`）进一步发现：`_CAGE_DEFS` 的 `filter_field`/`filter_value` 机制只支持单字段单值等值匹配，而 `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 四根笼子的真实映射需要"一字段多值析取"或"两字段合取"，属于机制扩展而非数据改动，与本 change"只换观测面、零机制改动"的性质不同。人在回路裁决（`## User Decisions (Interactive)` D-1/D-2）据此把范围收窄到"只做不需要改过滤机制的部分"。

## What Changes

- **重映射 `summary-missing` / `commit-not-found` 两根笼子**：`_CAGE_DEFS` 对应条目从 `kind: "auto_decide.decision"` + `trigger` 切到 `kind: "phase.exit"` + `filter_field: "outcome_reason"` + `filter_value`（与笼子名字面同名），照搬 `verify-tests-rerun` 的既有范式，零机制改动。原 `auto_decide.decision` 条目整条替换（不并存、不做并集/交集），但 `auto_decide.decision` 事件本身仍照常 emit，仍可用 `kapi telemetry tail --kind auto_decide.decision` 单独查询。
- **扩大 `deletion_candidates` 排除规则**：复用既有 `retained`/`retained_reason` 标注语义（`cage-retention-policy` 既有机制，`cage_stats()` 已按 `cage.get("retained")` 通用收集排除集，无需改代码逻辑），为一类"已知观测面存在系统性低估"的笼子加标注：**B 类（观测面错配）**—— 本次推后的四根（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`）——`kapi-run.md` 确有真实字面调用（经 grep 复核分别为 2/2/3/4 处非零），但已知需要多值析取或双字段合取才能精确挂载，当前 `auto_decide.decision` 观测面计数系统性低估（如 `archive-failed` 真实 ~43 次报 2），不构成"可安全删除"的证据。`stale`/`max-rounds`/`agent-timeout-exhausted` 均不在此排除集合内——经复核 `kapi-run.md` 第 703-720 行的 3d 决策表 + 通用分派调用 `kapi auto-decide --trigger <上表对应值>` 会以真实动态代入的方式调用这两个 trigger（此前用 literal grep `--trigger stale`/`--trigger max-rounds` 判定"从未调用"的方法论本身对模板化调用点失效），真实 telemetry 计数 `stale`=23（确凿非零触发）、`max-rounds`=0（真实未触发，可信信号）；`agent-timeout-exhausted` 同理经 grep 核实存在 4 处真实字面调用。三者的观测面均能捕获真实触发，零计数（如有）代表真实未触发，不构成排除依据，均已从此前误判的"排除集合"中移出。

## Non-Goals（MUST NOT）

- MUST NOT 扩展 `cage_stats()` 的过滤能力（多值析取 `filter_value: list` 或双字段合取 `filter_field2`）——这是 D-2 推后 change 的内容。
- MUST NOT 重映射 `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 的 `kind`/`filter_field`（推后到后续 change）。
- MUST NOT 新增任何 telemetry 事件种类或 emit 落点（`routing-violation`/`timeout-budget`/`record-timeout` 三根 `no_data` 笼子的接线属于另一性质，不在本 change 范围）。
- MUST NOT 改动任何笼子所守护的实际硬轨行为（本 change 只改仪表，不改硬轨判定逻辑）。
- MUST NOT 改动 `cage-retention-policy` 既有的 `retained` 语义或 `verify-tests-rerun` 的既有裁决。

## Capabilities

### New Capabilities

<!-- 无新增 capability；本 change 是对既有 cage-retention-policy 能力的扩展。 -->

### Modified Capabilities

- `cage-retention-policy`：新增两条 Requirement——① `summary-missing`/`commit-not-found` 的可信观测面挂载；② `deletion_candidates` 排除规则扩大到"已知观测面系统性低估"的笼子（不限于人工裁决保留单条）。

## Impact

- `src/kapi/telemetry.py`（`_CAGE_DEFS`：2 条 `kind`/`filter_field`/`filter_value` 改动 + 4 条新增 `retained`/`retained_reason` 标注，仅 B 类四根；`stale`/`max-rounds`/`agent-timeout-exhausted` 均不加标注）
- `tests/test_telemetry_cages.py`（既有断言若依赖 B 类四根笼子出现在 `deletion_candidates` 中，会因新增排除标注而失效，需同步更新为反映新排除集的断言；`stale`/`max-rounds` 不受本 change 排除标注影响，既有相关断言按其真实计数校验即可；新增覆盖两条重映射笼子计数正确性的用例）
- `openspec/specs/cage-retention-policy/spec.md`（新增两条 Requirement）
