# Pattern Interrogation — cages-observation-surface-fix

## Analogs

- `src/kapi/telemetry.py::_CAGE_DEFS`（第 565-596 行）：唯一的笼子定义表，每条是一个
  `dict`，字段 `name`/`kind`/`trigger`/`has_data`，可选 `filter_field`/`filter_value`/
  `retained`/`retained_reason`。本 change 只改这张表里指定条目的 `kind`/`filter_field`/
  `filter_value`，不改数据结构本身（字段已支持任意 `filter_field`，无需新增 schema）。
- `src/kapi/telemetry.py::cage_stats()`（第 602-687 行）：消费 `_CAGE_DEFS` 的计数器。
  关键行为：`filter_field` 存在时优先于 `trigger` 检查（671 行 `if filter_field is not
  None: ... elif trigger is not None`），且**只支持单一 `filter_field`/`filter_value`
  等值匹配**，不支持"一个字段多值"或"多字段联合"过滤——这是本 change 的核心机械约束，
  见 Open Questions #1、#3。
- `verify-tests-rerun` 条目（586-589 行）：本 change 明确要推广的既有范式——
  `kind: "phase.exit"` + `filter_field: "outcome_reason"` + `filter_value:
  "rerun-tests-failed"`，无 `trigger` 约束（`trigger: None`），不区分具体 phase。
  该条目同时演示了 `retained` 标注的写法（585-589 行注释块），本 change 若判定某笼子
  换面后仍需保留人在回路裁决，应照此格式续写，而不是发明新字段。
- `openspec/specs/cage-retention-policy/spec.md`：`retained` 标注语义与
  `deletion_candidates` 排除规则的既有裁决（Requirement "保留低触发但守真实故障类的笼子"
  / "deletion_candidates 排除已裁决保留的笼子"）。本 change 的 Non-Goal 明确不得动
  `verify-tests-rerun` 的 `retained` 裁决本身，但 `deletion_candidates` 计算逻辑
  （876-884 行 `retained_names` 排除集）是本 change 第 3 点"排除真实触发过的笼子"要
  扩展的落点——扩展方式待 Open Question #4 定夺。
- `src/kapi/telemetry.py::emit_phase_exit()`（906 行起）与调用方
  `src/kapi/pipeline.py::_do_phase_exit()`（393 行起，489-504 行透传
  `outcome_reason=extra.get("reason")`）：`phase.exit` 事件的 `outcome_reason` 字段
  **直接等于调用点 `extra["reason"]` 的字面值**，这是所有"改映射面"决策的事实基础——
  要核实一个笼子真的对应哪个 reason 值，必须读到具体调用点，不能靠名字猜。
- `src/kapi/pipeline.py`：`_do_phase_exit()` 各调用点是 `outcome_reason` 真值来源，
  已核实的 6 组：
  - 2263/2447 行：`reason="summary-missing"`（分别在 `implement`/`fix-rN` 阶段的
    summary 文件校验失败处）——两处字面值相同，天然合并，无需 phase 区分。
  - 2278/2467 行：`reason="commit-not-found"`（`implement`/`fix-rN` 阶段的 commit
    存在性校验失败）——同上，字面值相同。
  - 2242 行：`reason="implementer"`（`implement` 阶段 `commit=- 或 tests≠pass`）；
    2205/2216 行同阶段还有 `reason="result-line-missing"`/`"result-missing-keys"`。
  - 2430 行：`reason="fixer"`（`fix-rN` 阶段同类失败）；2395/2402 行同阶段还有
    `reason="result-line-missing"`/`"result-missing-keys"`——**与 implement 阶段的字面值
    完全相同**，仅靠 `outcome_reason` 无法区分该记一次 `implementer-failed` 还是
    `fixer-failed`（见 Open Question #3）。
  - 1505/1565/1627/1694 行（+1512/1572/1634/1701 一带的其余 5 个 `archive` 阶段失败
    分支：`git-missing`/`openspec-missing`/`openspec-subprocess-failed`/
    `openspec-archive-failed`/`git-add-failed`/`git-head-failed`）：`archive` 阶段
    **共 ~10 种失败 `reason`**，编排层补充材料只列出了其中 3 种
    （`openspec-archive-aborted`/`openspec-validate-failed`/`commit-chain-broken`），
    遗漏了 `git-commit-failed`（实测 11 次，非零）等其余 6-7 种（见 Open Question #2）。
  - 1196 行（`pipeline.py`）/1104 行（`spec_pipeline.py`）：
    `error_code = f"{selected_engine}-exec-failed"`（即 `codex-exec-failed`/
    `claude-exec-failed`）——**这条走的是 `phase=review-rN`**，而 `_do_phase_exit()`
    第 536 行 `if not (phase.startswith("review-r") or ...)` **显式排除 `review-r*`
    阶段不发 `phase.exit` telemetry 事件**，改发 `kind="review.round"`
    （`emit_review_round()`，972 行起，1022 行同样有 `outcome_reason` 字段）。也就是说
    `codex-failed` 笼子的真实观测面候选是 `review.round`，**不是** `phase.exit`——
    编排者补充材料默认它该照搬 `phase.exit` 范式，与代码事实不符，见 Open Question #2。
- `plugins/kapi/commands/kapi-run.md`：`--trigger <值>` 的**全部实际调用点**
  （grep 全文只有 8 种字面 trigger 真的被调用：`merge-evicted`/`budget-check-failed`/
  `budget-exhausted`/`implementer-failed`/`agent-timeout-exhausted`/`codex-failed`/
  `fixer-failed`/`archive-failed`）。`stale`/`max-rounds`/`summary-missing`/
  `commit-not-found` **从未**以字面 `--trigger` 值出现在该文件——尤其 844 行明文规则
  "`kapi implement record`/`kapi fix record` 返回 `.ok=false` 或
  `needs-user-decision` 时……必须立即进入 3d 决策点（trigger=`implementer-failed`
  或 `fixer-failed`）"，说明 `summary-missing`/`commit-not-found` 这两个 trigger 字面值
  在当前编排逻辑下**在 `auto_decide.decision` 观测面上永远不会被真实调用**——与它们
  在 `_CAGE_DEFS` 里报 0 触发完全吻合，且这不是巧合而是编排逻辑的必然结果。

  **round 3 spec-fix 修正**：以上"8 种字面 trigger"的枚举方法论（literal grep 匹配
  `--trigger <字面值>`）对 `stale`/`max-rounds` 得出的"从未被调用"结论是**错的**，须
  纠正并作废，MUST NOT 再引用。`kapi-run.md` 第 703-712 行的 3d 决策表把 `stale`
  （"3b review 卡死 `stale=true`"）与 `max-rounds`（"3b review 卡死，轮次越上限"）
  列为合法触发场景，第 720 行的通用分派调用 `DEC=$(kapi auto-decide --trigger
  <上表对应值> --seq $SEQ --apply)` 正是这两个场景的实际调用落点——`<上表对应值>`
  是按表动态代入的占位符，literal grep 天然匹配不到 `--trigger stale`/`--trigger
  max-rounds` 字面串，这只说明"字面 grep 对模板化调用点失效"，不说明调用路径不存在。
  真实 telemetry 计数为佐证：`stale` 实测 23 次（确凿非零真实触发），`max-rounds`
  实测 0 次（真实未触发的可信信号，非观测缺失）。`summary-missing`/`commit-not-found`
  的结论不受此修正影响——3d 决策表本身不含这两个 trigger 值，它们确实从未在
  `auto_decide.decision` 观测面上被调用，这部分分析仍然成立。
- `plugins/kapi/commands/kapi-run.md` 850 行：`agent-timeout-exhausted` 的
  真实语义是"**in-session** coder 用 `kapi agent timeout-budget` 取得的预算耗尽"，
  与 `src/kapi/coder.py` 589/817 行 `reason="coder-timeout"`（headless 子进程
  `subprocess.TimeoutExpired`）是**两条不同代码路径**，不能靠名字相似互相替代——
  `agent-timeout-exhausted` 依赖的 `kapi agent record-timeout` emit 落点本身就是
  `_CAGE_DEFS` 里 `has_data: False` 的 `record-timeout` 笼子（591-595 行），即
  `agent-timeout-exhausted` 唯一潜在的"phase.exit 替代面"其实也没接线，见
  Open Question #2。

## Assumptions

- `_CAGE_DEFS` 里 `filter_field`/`filter_value` 目前只支持**单字段单值等值匹配**
  （`cage_stats()` 671 行 `if ev.get(filter_field) != filter_value: continue`）。
  凡是需要"一根笼子对应多个 reason 值"（如 `codex-failed` ← `codex-exec-failed` +
  `claude-exec-failed`；`archive-failed` ← 多达 ~7-10 种 `archive` 阶段失败 reason）
  或"需要联合两个字段才能消歧"（如 `implementer-failed` vs `fixer-failed` 在
  `result-line-missing`/`result-missing-keys` 上字面值相同，只能靠 `phase` 字段区分）
  的场景，都要求扩展 `cage_stats()` 的过滤能力（如 `filter_value` 允许传 list，或新增
  `filter_field2`/`filter_value2`），这是确定性代码改动，不属于"只改 `_CAGE_DEFS` 数据"
  的最小改法——本 change 要不要做这层机制扩展，还是先用更粗粒度的字段（如只用 `phase`
  而非 `outcome_reason`）绕开，留给 Open Question #1/#3 由人裁决。
- `archive-failed` 笼子的真实观测面就是 `phase.exit` + `phase=="archive"`，因为
  `kapi archive run` 内部所有失败分支都会先经过 `_do_phase_exit(p, seq, "archive",
  status="failed", ...)` 才返回给编排层，编排层再无条件以 `--trigger archive-failed`
  调 `auto-decide`（`kapi-run.md` 728/765 行：`若该命令失败（.ok != true）……以
  --trigger archive-failed 二次调用`）——即"archive 阶段任意失败" ⟺ "auto_decide
  记一次 archive-failed"，是严格的一对多映射（一个 auto_decide 事件对应恰好一次
  `phase.exit` 失败，但该失败可能是 ~10 种 reason 之一）。
- `implementer-failed`/`fixer-failed` 与之类似：编排层规则（844 行）是"`kapi
  implement/fix record` 返回 `.ok=false`/`needs-user-decision` ⟹ 无条件触发对应的
  `implementer-failed`/`fixer-failed`"，与具体细分 reason 无关。这意味着这两根笼子
  概念上统计的是"该阶段任意失败"，而不是某个具体 reason——若要用 `outcome_reason`
  做 `filter_value`，正确的值集合应是该阶段全部失败 reason 的并集，而非只挑一两个
  看起来像名字的（如误以为只挑 `"implementer"`/`"fixer"` 两个字面值，会漏掉
  `result-line-missing`/`result-missing-keys` 等，导致仍然低估）。
- `summary-missing`/`commit-not-found` 是唯二"字面 reason 值与笼子名完全相同、且在
  `implement`/`fix-rN` 两阶段值相同、可以直接单值 1:1 映射"的笼子，不受上述多值/多字段
  问题困扰，是本 change 范围内**风险最低、可直接照搬 `verify-tests-rerun` 范式**的两条。
- `stale`/`max-rounds` 目前在 `kapi-run.md` 全文搜索不到任何字面 `--trigger stale`/
  `--trigger max-rounds` 调用点，说明它们当前在 `auto_decide.decision` 观测面上本就
  不会被真实调用（`_CAGE_DEFS` 里标 `has_data: True` 值得怀疑，但这不属于本 change
  "换观测面"的范围——编排者补充材料已把这两个归为"确无 phase.exit 对应物"一类，本 change
  按 Non-Goals 要求原样保留其 `auto_decide.decision` 定义，只补充"零计数不可信"的
  声明性标注，不新增/不改映射面）。
  **round 3 spec-fix 修正（作废）**：本条"本就不会被真实调用"的结论有误——`kapi-run.md`
  第 703-720 行的 3d 决策表 + 通用分派调用 `--trigger <上表对应值>` 会以动态代入的方式
  真实调用这两个 trigger，literal grep 找不到字面串只是核实方法对模板化调用点失效，不代表
  调用路径不存在；真实计数 `stale`=23（非零）/`max-rounds`=0（真实未触发）证实二者的
  `auto_decide.decision` 观测面本身就能捕获真实触发。据此二者 MUST NOT 补充"零计数不可信"
  的声明性标注，也 MUST NOT 加 `retained`/`retained_reason`——按既有语义正常参与判定即可，
  详见 design.md "零计数语义的澄清" round 3 修正记录。
- `agent-timeout-exhausted` 表面上像"该有 phase.exit 对应物"（毕竟 timeout 类失败很常见），
  但深挖后发现它绑定的是 in-session Task 预算记账机制（`record-timeout` 事件），该机制
  本身是 `no_data`（未接线），而 headless 子进程超时（`coder-timeout`）是完全不同的代码
  路径——因此 `agent-timeout-exhausted` 实质上和 `stale`/`max-rounds` 归为同一类
  "无可信 phase.exit 替代面"，不能因为名字里有 "timeout" 就和 `coder-timeout`
  reason 强行拉郎配。**round 2 spec-fix 修正（作废）**：经复核 `agent-timeout-exhausted`
  在 `kapi-run.md` 存在 4 处真实字面 `--trigger agent-timeout-exhausted` 调用
  （346/363/551/567 行），其 `auto_decide.decision` 观测面本身就能捕获真实触发，
  不属于"无可信替代面"这一类，不应与 `stale`/`max-rounds` 并列，详见 design.md
  "D-4 事后修正（round 2 spec-fix）"。
- `deletion_candidates` 的现有排除机制（`retained_names`，`telemetry.py` 876-884 行）
  只按笼子名过滤 `stats["untriggered"]` 列表，本 change 若要"排除在真实观测面上触发过的
  笼子"，改动落点应在这里，但具体是"新增一种排除类别（如 `single-surface`/
  `cross-checked`）"还是"复用 `retained` 语义（每个换面笼子都手写 `retained_reason`）"
  是 design 阶段要定的，本盘问不预判（Open Question #4）。

## Open Questions

- 1. `filter_field`/`filter_value` 目前只支持单值等值匹配。至少 `codex-failed`
  （2 个 reason 值）与 `archive-failed`（约 7-10 个 reason 值，且 `git-commit-failed`
  等编排者材料未列全）需要"一个字段多值"匹配。请裁决改动形态：(a) 把 `filter_value`
  改为可接受 `list[str]`（`cage_stats()` 改用 `in` 判断，`filter_value` 为单值时兼容
  旧写法）；(b) 新增 `filter_values`（复数）字段并存，`filter_value` 保留给单值笼子；
  (c) 其它形态。这是本 change 里**唯一必须触碰 `cage_stats()` 代码逻辑**（而非只改
  `_CAGE_DEFS` 数据）的地方，请确认是否仍属于"范围务必小"的可接受改动，还是应该把
  多值笼子（`codex-failed`/`archive-failed`）拆成更小的后续 change。
- 2. `archive-failed` 的完整 `phase="archive"` 失败 reason 集合实测有 ~10 种
  （`git-missing`/`commit-chain-broken`/`openspec-missing`/
  `openspec-subprocess-failed`/`openspec-validate-failed`/`openspec-archive-failed`/
  `openspec-archive-aborted`/`git-add-failed`/`git-commit-failed`/`git-head-failed`），
  但编排者补充材料只点名 3 种（遗漏至少 `git-commit-failed`，实测非零 11 次）。
  请裁决：`archive-failed` 笼子的 `filter_value` 列表应覆盖 `archive` 阶段的**全部**
  失败 reason（贴合"任意 archive 失败即触发 auto_decide"的编排真相），还是只覆盖
  编排者材料点名的 3 种（可能系统性低估，重蹈本 change 想修复的覆辙）？类似地，
  `codex-failed` 是否也应确认 `review.round` 而非 `phase.exit` 才是正确 `kind`
  （见 Analogs 最后一条）——若成立，`codex-failed` 与 `archive-failed` 分属两种不同
  `kind`，`verify-tests-rerun` 范式不能不加区分地照搬到所有笼子。
- 3. `implementer-failed` vs `fixer-failed` 在 `result-line-missing`/
  `result-missing-keys` 两个 reason 字面值上完全相同（`implement` 与 `fix-rN`
  两阶段共用同一套错误码），仅靠 `outcome_reason` 过滤无法区分该记哪一个笼子，需要
  同时约束 `phase` 字段（`implement` vs `fix-r*`），而当前过滤机制只支持单字段。这与
  Open Question #1 是同一机械限制的另一种表现（这次是"需要两个字段的合取"而不是
  "一个字段的多值析取"）。请裁决是否要把 `implementer-failed`/`fixer-failed`
  一并纳入本 change，还是仅先落地无此问题的 `summary-missing`/`commit-not-found`
  （及可能的 `archive-failed`，如果只用 `phase=="archive"` 不区分具体 reason 也能
  满足语义），把 `implementer-failed`/`fixer-failed` 的精确映射作为后续 change
  （保持"范围务必小"）？
- 4. 双观测面语义：若某笼子换面后，`auto_decide.decision` 与新的 `phase.exit`/
  `review.round` 观测面理论上会对**同一次真实失败**各留一条痕迹（编排层先触发
  `_do_phase_exit` 记 phase.exit，再无条件调 `auto-decide` 记 auto_decide.decision），
  重新映射后 `_CAGE_DEFS` 该条目的 `kind` 是彻底切换到新观测面（原
  `auto_decide.decision` 条目整条替换，只保留一种观测面，不做并集/交集），还是保留
  两条独立统计、在输出里分开报告？编排者补充材料倾向"整条替换"（照搬
  `verify-tests-rerun` 只有一个 `kind`），但请人确认这不会丢失"该笼子在 --auto
  档也确实按预期动作收敛"这一独立可观测性（`auto_decide.decision` 目前还记录了
  `action`/`reason` 等 phase.exit 没有的决策语义字段，纯粹切换观测面是否会丢失这部分
  信息，是否需要在 design 里说明"此信息本就不是 cage 触发计数关心的，仍可从
  `kapi telemetry tail --kind auto_decide.decision` 单独查"）？
- 5. `deletion_candidates` 排除规则的扩展形态：本 change 目标 3 是"排除在真实观测面上
  触发过的笼子"，但对 `stale`/`max-rounds`/`agent-timeout-exhausted` 这类"确认无
  可信 phase.exit 替代面、只能留在 auto_decide.decision 单一观测面"的笼子，
  `deletion_candidates` 现有逻辑不变——它们仍可能因为该唯一观测面 0 触发而被列为
  删除候选。是否需要为这三根笼子也补一条"MUST NOT 仅凭零计数删除"的排除或警示标注
  （即便本 change 不改它们的 `kind`），还是维持现状、只在 `pattern-interrogation`/
  `design` 里做文字声明、不动代码判定逻辑？这决定了 `deletion_candidates` 排除集合
  的最终范围是"只排除已换面命中的笼子"还是"额外扩大到已知单一观测面局限的笼子"。


## User Decisions (Interactive)

### 裁决总原则：本 change 只做「不需要改过滤机制」的部分

盘问揭示了一个我在下达目标时不知道的机械限制：`filter_field`/`filter_value` 只支持**单字段单值等值**匹配，而多数笼子的真实映射需要「一字段多值析取」（`codex-failed`/`archive-failed`）或「两字段合取」（`implementer-failed`/`fixer-failed` 靠 `phase` 区分）。

本 change 的**目的**是让 `deletion_candidates` 恢复为可信的松绑依据，**不是**把所有笼子都映射正确。达成目的的最小充分集是：**确保 `deletion_candidates` 里不再出现零计数不可信的笼子**。据此裁决如下。

### D-1 — 只重映射有干净单值对应物的笼子：`summary-missing` / `commit-not-found`

**裁决：本 change 只重映射这两根。** 二者在 `phase.exit` 上有字面同名、无歧义、无需多值或合取的 `outcome_reason` 对应物（实测 18 次 / 4 次），可直接照搬 `verify-tests-rerun` 的既有范式，**零机制改动**。

`commit-not-found` 尤其重要：它守的是 coder 编造 commit hash 的复发模式，而它此刻正被列为删除候选。

### D-2 — 需要机制扩展的笼子全部推后，本 change MUST NOT 触碰

**裁决：`codex-failed` / `archive-failed` / `implementer-failed` / `fixer-failed` 不在本 change 范围内。**

理由：它们都需要先扩展 `cage_stats()` 的过滤能力（多值析取或双字段合取），那是一次**机制改动**，与本 change「换观测面」的性质不同。混进来会让范围失控——2026-08-05/06 的实测是范围守得住的 change round-0 只有 2 条 blocking，守不住的有 8-9 条。

design MUST 显式记录这四根笼子的已知错配与推后理由，并写明它们**当前计数系统性低估、不可作为删除依据**（由 D-4 的排除规则兜住）。

同时 MUST 记录盘问纠正我的两处事实：`codex-failed` 的真实观测面是 `review.round` 而非 `phase.exit`（`_do_phase_exit` 对 `review-r*` 不 emit）；`archive-failed` 的失败 reason 实测约 10 种，我给的 3 种清单不全（漏了实测 11 次的 `git-commit-failed`）。

### D-3（Q4）— 换面即整条替换，不做并集

**裁决：重映射的笼子 `kind` 彻底切换到新观测面，原 `auto_decide.decision` 条目整条替换，MUST NOT 保留双条目、MUST NOT 做并集或交集计数。**

理由：照搬 `verify-tests-rerun` 的既有形态（单一 `kind`），避免同一次真实失败被计两次。

关于「丢失 --auto 档收敛语义可观察性」的担忧：`auto_decide.decision` 事件本身仍在 emit、仍可用 `kapi telemetry tail` 单独查询，本 change 只改「cages 用哪个面计数」，不删任何事件。design MUST 写明这一点，避免读者误以为决策语义被丢弃。

### D-4（Q5）— `deletion_candidates` 排除规则扩大到「已知单一观测面」的笼子

**裁决：MUST 扩大排除集合。** 除既有的 `retained` 排除外，新增一类排除依据：笼子被标注为**已知观测面存在系统性低估**时，MUST NOT 仅凭零计数进入 `deletion_candidates`。

适用对象至少包括：
- `stale` / `max-rounds` / `agent-timeout-exhausted` —— 经 grep 核实，这些 trigger 在 `kapi-run.md` 中从未被作为字面 `--trigger` 调用，其零计数**不是「没触发过」的证据，而是「从未被观测」**
- D-2 推后的四根（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`）—— 已知错配、计数系统性低估

理由：`deletion_candidates` 的语义是「有充分观测证据表明该笼子不再需要」。零计数若来自观测缺失而非真实未触发，就构不成证据。**不排除它们，本 change 就没有真正修好这个仪表。**

标注形态由 write 轮按仓库既有风格定（参照 `retained` / `retained_reason` 的既有形态），但 MUST 携带持久的理由说明，MUST NOT 只是一个裸布尔值。

**D-4 事后修正记录（不改原文，仅追加纠正指针）**：D-4 原文对"适用对象"的两处事实前提均已被后续 spec-fix 复核推翻——round 2 spec-fix 纠正了 `agent-timeout-exhausted`（`kapi-run.md` 实测 4 处真实字面调用，不属于"从未被作为字面 `--trigger` 调用"）；round 3 spec-fix 进一步纠正了 `stale`/`max-rounds`（`kapi-run.md` 第 703-720 行的 3d 决策表 + 通用分派调用会以动态代入方式真实调用这两个值，literal grep 找不到字面串只是核实方法失效，不是调用路径不存在；真实计数 `stale`=23/`max-rounds`=0 佐证）。以上原文按契约保留不改，实际执行以 `design.md` "D-4 事后修正（round 2 / round 3 spec-fix）"与"零计数语义的澄清"末尾修正记录为准：最终排除集合仅剩 D-2 推后的四根（`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`），不含 `stale`/`max-rounds`/`agent-timeout-exhausted`。

### D-5 — 明确不做的事

- MUST NOT 新增任何 telemetry 事件种类或 emit 落点（`routing-violation` / `timeout-budget` / `record-timeout` 三根 `no_data` 笼子需要新增 emit，属另一性质，显式列 Non-Goal）
- MUST NOT 改动任何笼子所守护的实际硬轨行为
- MUST NOT 改动 `cage-retention-policy` 既有的 `retained` 语义（`verify-tests-rerun` 的 retained 裁决不受影响）
- MUST NOT 扩展 `cage_stats()` 的过滤能力（那是 D-2 推后 change 的内容）

### D-6 — 验收必须用真实事件流自证

**裁决：本 change 落地后，MUST 能用真实事件流验证修复生效**：重映射后 `summary-missing` / `commit-not-found` 的计数应与 `kapi telemetry agg` 的 `reasons` 字段一致（分别约 18 / 4，具体数随窗口变化），且二者 MUST NOT 再出现在 `deletion_candidates` 中。tasks.md MUST 含该验收步骤。
