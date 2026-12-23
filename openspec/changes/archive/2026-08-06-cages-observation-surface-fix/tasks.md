# cages-observation-surface-fix — Tasks

## 0. 落点清单（确定性枚举，MUST 对着命令逐项勾完）

### 0.1 `_CAGE_DEFS` 中需重映射 `kind`/`filter_field`/`filter_value` 的条目（2 处）

命令：
```bash
grep -n '"summary-missing"\|"commit-not-found"' src/kapi/telemetry.py
```
匹配（2 处，均在 `_CAGE_DEFS` 列表内）：
```
573:    {"name": "summary-missing",       "kind": "auto_decide.decision", "trigger": "summary-missing",          "has_data": True},
574:    {"name": "commit-not-found",      "kind": "auto_decide.decision", "trigger": "commit-not-found",         "has_data": True},
```

### 0.2 `_CAGE_DEFS` 中需新增 `retained`/`retained_reason` 标注的条目（4 处，D-4 经 round 3 spec-fix 收窄后仅 B 类；`stale`/`max-rounds`/`agent-timeout-exhausted` 经复核均不在此列，见下）

命令：
```bash
grep -n '"name": "codex-failed"\|"name": "archive-failed"\|"name": "implementer-failed"\|"name": "fixer-failed"' src/kapi/telemetry.py
```
匹配（4 处）：
```
570:    {"name": "codex-failed", ...}
571:    {"name": "implementer-failed", ...}
572:    {"name": "fixer-failed", ...}
575:    {"name": "archive-failed", ...}
```

`stale`（567 行）/`max-rounds`（568 行）MUST NOT 加此标注：`plugins/kapi/commands/kapi-run.md` 第 703-712 行 3d 决策表将二者列为合法触发场景，第 720 行通用分派调用 `kapi auto-decide --trigger <上表对应值>` 按表动态代入真实调用——literal grep（`grep -c -- "--trigger stale"`/`"--trigger max-rounds"`）对模板化调用点必然失效，不能作为"从未调用"证据；真实计数 `stale`=23（非零真实触发）、`max-rounds`=0（真实未触发的可信信号），round 3 spec-fix 已纠正此前把二者归为"A 类（从未被调用）"的错误论据。

`agent-timeout-exhausted`（569 行）MUST NOT 加此标注：`grep -c -- "--trigger agent-timeout-exhausted" plugins/kapi/commands/kapi-run.md` 复核为 4（346/363/551/567 行真实调用），说明其当前观测面能捕获真实触发，零计数（如有）是真实未触发而非观测缺失，不满足本 Requirement 的排除条件。

### 0.3 `_do_phase_exit` 中 `summary-missing`/`commit-not-found` 的真值来源调用点（4 组，用于验证 `outcome_reason` 字面值）

命令：
```bash
grep -n 'summary-missing\|commit-not-found' src/kapi/pipeline.py
```
匹配（implement 阶段 2263/2278 行；fix-rN 阶段 2447/2467 行，字面值两阶段相同）：
```
2263:                extra={"reason": "summary-missing", "summary": summary_path},
2278:            extra={"reason": "commit-not-found", "commit": commit},
2447:                extra={"reason": "summary-missing", "summary": summary_path},
2467:            extra={"reason": "commit-not-found", "commit": commit},
```

### 0.4 现存会被本次改动打破的测试断言（1 文件）

命令：
```bash
grep -n "max-rounds\|deletion_candidates\|retained" tests/test_telemetry_cages.py
```
用途：`test_cli_cages_basic`（第 165 行起）当前断言 `"max-rounds" in result["deletion_candidates"]`。经 round 3 spec-fix 纠正，本 change **不再**给 `max-rounds` 加 `retained` 标注（`stale`/`max-rounds` 均已从排除集合移出，见 0.2），故该断言按 `max-rounds` 真实计数（实测 0，未触发）继续成立，**MUST NOT 改动**这条断言。真正会因本 change 新增排除标注而失效的，是若测试里存在依赖 B 类四根笼子（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`）出现在 `deletion_candidates` 的断言——这类断言 MUST 同步改为断言"不在 `deletion_candidates`、在 `retained` 中"。

## 1. `_CAGE_DEFS` 重映射（对应落点 0.1）

- [x] 1.1 `summary-missing` 条目：`kind` 改为 `"phase.exit"`，`trigger` 改为 `None`，新增 `filter_field: "outcome_reason"` / `filter_value: "summary-missing"`（照搬 `verify-tests-rerun` 字段形态，567-576 行附近就近改）
- [x] 1.2 `commit-not-found` 条目：同上，`filter_value: "commit-not-found"`
- [x] 1.3 确认改动前后条目仍是单条（未新增第二条目、未保留旧 `auto_decide.decision` 版本），满足 D-3"整条替换"

## 2. `deletion_candidates` 排除规则扩大（对应落点 0.2，D-4 经 round 3 spec-fix 收窄）

- [x] 2.1 为 `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`（B 类，观测面错配）四条 `_CAGE_DEFS` 条目各加 `retained: True` + `retained_reason`（说明：当前 `auto_decide.decision` 观测面系统性低估，精确映射需要机制扩展、已推后至后续 change，附本 change design.md "推后四根的已知错配" 一节的量化依据，如 `archive-failed` 真实 ~43 次报 2）
- [x] 2.2 确认 `cage_stats()`/`cli_cages()` 代码逻辑 **零改动**——`retained_names` 集合本就通用收集 `cage.get("retained")`，本任务只改数据，不改函数体（对应 Non-Goals "MUST NOT 扩展 cage_stats() 的过滤能力"）
- [x] 2.3 确认 `stale`/`max-rounds`/`agent-timeout-exhausted` 三条 `_CAGE_DEFS` 条目 **不加** `retained`/`retained_reason` 标注：`kapi-run.md` 第 703-720 行的 3d 决策表 + 通用分派调用证实 `stale`/`max-rounds` 存在真实动态调用路径（`stale` 实测 23 次、`max-rounds` 实测 0 次，均为可信计数，非观测缺失），`agent-timeout-exhausted` 经 round 2 spec-fix 复核同理有 4 处真实字面调用；三者按现有语义正常参与 `deletion_candidates` 判定

## 3. 测试更新（对应落点 0.4）

- [x] 3.1 `tests/test_telemetry_cages.py::test_cli_cages_basic`：既有断言 `"max-rounds" in deletion_candidates` 反映的是 `max-rounds` 真实计数为 0 的可信信号，本 change **不**给 `max-rounds` 加 `retained` 标注，**MUST NOT** 改动这条断言；若测试文件中存在依赖 B 类四根笼子（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`）出现在 `deletion_candidates` 的断言，才需要改为反映新排除集的断言（`not in deletion_candidates` 且 `in retained`）
- [x] 3.2 新增用例：构造 `phase.exit` + `outcome_reason="summary-missing"` / `"commit-not-found"` 事件，断言 `cage_stats()` 对这两根笼子的计数来自新 `kind`，且不再受 `auto_decide.decision` + `trigger` 事件影响（即旧观测面上的事件不再贡献计数，验证 D-3"整条替换"）
- [x] 3.3 新增用例：构造窗口内 `runs_observed >= min_runs`、上述 B 类四根 `retained` 笼子计数为 0 的场景，断言它们出现在 `stats["untriggered"]`（沿用既有语义）但 **不** 出现在 `cli_cages` 输出的 `deletion_candidates` 中，同时出现在 `retained` 列表；`stale`/`max-rounds` MUST NOT 纳入此用例（它们不加 `retained` 标注，按真实计数正常参与判定）
- [x] 3.4 `uv run pytest tests/test_telemetry_cages.py -v` 全绿；`uv run pytest tests/test_reduce_review_fix_cost.py -v` 全绿（既有 `verify-tests-rerun` 相关用例不受影响，回归确认）

## 4. spec 更新

- [x] 4.1 `openspec/specs/cage-retention-policy/spec.md`：新增两条 `ADDED Requirements`——① `summary-missing`/`commit-not-found` 挂载可信观测面；② `deletion_candidates` 排除规则扩大到已知观测面系统性低估的笼子（见 `specs/cage-retention-policy/spec.md` delta）
- [x] 4.2 `openspec validate cages-observation-surface-fix --type change --strict` 通过

## 5. 验收（D-6，MUST 用真实事件流自证）

- [x] 5.1 落地后跑 `kapi telemetry cages --since 90d`，记录 `summary-missing`/`commit-not-found` 的计数（即 `cage_stats()` 结果，记为左边）
- [x] 5.2 用**同一个 `--since 90d` 窗口**，在同一份事件流上统计满足 `kind == "phase.exit"` 且 `outcome_reason == "summary-missing"`（或 `"commit-not-found"`）的事件条数（记为右边，例如用 `kapi telemetry agg --by phase --since 90d` 输出中对应 reason 字段核对，或直接对原始事件流过滤计数）；断言左边 **==** 右边（精确相等，非"附近"/"量级相符"）。pattern-interrogation 实测的 18/4 只作背景说明，不作为断言目标写入报告
- [x] 5.3 确认：**若** 5.1/5.2 得到的计数 > 0，**则** `kapi telemetry cages` 输出的 `deletion_candidates` 中 **不含** `summary-missing`/`commit-not-found`；**若** 该计数为 0，则该笼子出现在 `deletion_candidates` 中是**正确行为**（可信的零触发证据），MUST NOT 视为回归或缺陷
- [x] 5.4 确认 `deletion_candidates` 中 **不含** `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`，且这 4 者均出现在输出的 `retained` 列表中（这是显式、无条件的 `retained` 标注，与 5.3 针对 `summary-missing`/`commit-not-found` 的计数驱动判定性质不同）；`stale`/`max-rounds`/`agent-timeout-exhausted` 均不在本 change 的 `retained` 标注范围内，三者是否出现在 `deletion_candidates` 由其真实计数决定，不作强制断言

## 6. Fix Round 1（F3：retained 只防误删，未防误读已知错误计数）

- [x] 6.1 为 B 类四根笼子（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`）的 `_CAGE_DEFS` 条目新增 `observation_mismatch: True` 标注；`cage_stats()` 对标注该字段的笼子完全跳过按当前（已知错配）过滤条件的计数，直接归入 `no_data`（`cages` 字段占位值为 `0`），不再落入 `untriggered`——纠正 F3 指出的"retained 只防止被误删，未防止被误读为真实低计数"问题
- [x] 6.2 更正原 3.3 中"这四根笼子出现在 `untriggered`"的表述/断言：`tests/test_telemetry_cages.py::test_b_class_cages_retained_excluded_from_deletion_candidates` 已改为断言这四根出现在 `no_data`、不出现在 `untriggered`，`cages[name] == 0`
- [x] 6.3 新增回归 `test_b_class_cages_no_data_even_when_trigger_events_present`：构造真实存在 `auto_decide.decision + trigger=<b-class>` 事件（按旧过滤条件会算出非零计数）的场景，断言 `cages` 字段仍为 `0` 且笼子仍归 `no_data`，证明"即使能算出一个非零数，也不得输出"
- [x] 6.4 同步更新 `specs/cage-retention-policy/spec.md`：新增 Requirement「观测面已知错配的笼子不得输出已知错误的计数」+ 两条 Scenario，明确 MUST NOT 选择"实现 phase.exit/review.round 多值析取或字段合取过滤"这条路（范围外，机制扩展仍推后），仅收窄到"归 no_data、不得误读"
- [x] 6.5 `uv run pytest tests/test_telemetry_cages.py -v` 全绿
