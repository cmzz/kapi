# cages-observation-surface-fix — Design

## 不变量 3 自问：「加这个是因为去掉人了吗？」—— 不是

本 change **不新增任何硬轨**。它改的是 `_CAGE_DEFS` 里的观测面配置——决定"一次真实失败该被记进哪个 telemetry `kind`"——不是决定"该不该拦"的判定逻辑本身。硬轨（笼子）的判定代码、拦截条件、拒绝文案全部不动。

之所以仍要显式过这道自问：仪表失真的下游后果**正是**在悄悄鼓励"去掉人"——`deletion_candidates` 是喂给 `/kapi-analyze` 与 `--auto` 档人工/自动裁决的信号，若它把真正在守故障的笼子（`commit-not-found`：守 coder 编造 commit hash 的复发模式，真实触发 4 次却报 0）标成"删除候选"，后果是人或 auto-decide 依据这份失真信号真的把它删掉——**那才是不经过深思就去掉人（审查）的路径**。本 change 的目的是掐断这条路径的起点：修好仪表，让"删不删"这个决策本身重新建立在真实观测证据上，而不是替换掉任何一层判断。

## Pattern Mapping

> 以下 `## Open Questions` + `## User Decisions (Interactive)` 段落原样摘自
> `openspec/changes/cages-observation-surface-fix/pattern-interrogation.md`
> （该文件含 `## User Decisions (Interactive)` 标题，按契约走此分支）。

### Open Questions（原样摘录）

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

### User Decisions（原样摘录，节选自 `## User Decisions (Interactive)` 全文，D-1～D-6 见该文件）

- **D-1**：本 change 只重映射 `summary-missing`/`commit-not-found`（干净单值对应物，零机制改动）。
- **D-2**：`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 全部推后，本 change MUST NOT 触碰；design MUST 记录已知错配与推后理由。
- **D-3**：换面即整条替换，不做并集/交集；`auto_decide.decision` 事件仍照常 emit，可独立查询。
- **D-4**：`deletion_candidates` 排除规则扩大到"已知单一观测面局限"的笼子（`stale`/`max-rounds`/`agent-timeout-exhausted` + D-2 推后四根），标注形态复用 `retained`/`retained_reason`，MUST NOT 只是裸布尔值。
- **D-5**：明确不做的事（见 proposal.md Non-Goals，与 D-5 一一对应）。
- **D-6**：验收 MUST 用真实事件流自证（见下 "验收口径"）。

**D-4 事后修正（round 2 spec-fix）**：D-4 原文把 `agent-timeout-exhausted` 与 `stale`/`max-rounds` 并列为"从未被观测"，经 spec review 复核该前提有误——`kapi-run.md` 实测存在 4 处真实字面 `--trigger agent-timeout-exhausted` 调用。故本设计**不采纳** D-4 原文里将 `agent-timeout-exhausted` 纳入排除集合的部分，具体落地以下文"零计数语义的澄清"末尾的修正记录与"验收口径"第 3 点为准：排除集合收缩为六根（`stale`/`max-rounds` + D-2 推后四根），不含 `agent-timeout-exhausted`。D-4 关于"标注形态复用 `retained`/`retained_reason`"与其余五根笼子的裁决不变。

**D-4 事后修正（round 3 spec-fix，叠加在 round 2 之上）**：round 2 收缩后的六根排除集合里，`stale`/`max-rounds` 部分同样有误——round 2 沿用的排除依据（literal grep `--trigger stale`/`--trigger max-rounds` 为 0）方法论本身就不成立：这两个 trigger 是通过 `kapi-run.md` 第 703-712 行 3d 决策表 + 第 720 行通用分派调用 `kapi auto-decide --trigger <上表对应值>` 动态代入调用的，literal grep 对模板化调用点必然失效，不能作为"从未被调用"的证据；真实 telemetry 计数 `stale`=23（非零，确凿触发过）、`max-rounds`=0（真实未触发，是可信信号而非观测缺失）进一步反证。故本设计**不采纳** D-4 原文里将 `stale`/`max-rounds` 纳入排除集合的部分，具体落地以"零计数语义的澄清"末尾 round 3 修正记录与"验收口径"第 3 点为准：排除集合由六根进一步收缩为四根（仅 D-2 推后四根，即 `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`），不含 `stale`/`max-rounds`/`agent-timeout-exhausted`。D-4 关于"标注形态复用 `retained`/`retained_reason`"对剩余四根笼子的裁决不变。

本设计据以下裁决执行（`agent-timeout-exhausted`、`stale`、`max-rounds` 三者均按上述两轮修正记录调整，均不纳入排除集合），其余未偏离任何一条。

## 推后四根的已知错配（MUST 如实记录）

`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` **不在本 change 范围内**，但盘问核实出的事实纠正必须留痕，供后续 change 直接引用，避免重新踩坑：

1. **`codex-failed` 的真实观测面是 `review.round`，不是 `phase.exit`**。`src/kapi/pipeline.py` 第 1196 行（及 `spec_pipeline.py` 第 1104 行）生成 `error_code = f"{selected_engine}-exec-failed"`，但这条错误码出现在 `phase="review-rN"`。`_do_phase_exit()` 第 536 行 `if not (phase.startswith("review-r") or ...)` **显式排除 `review-r*` 阶段不 emit `phase.exit`**——真正落盘的是 `kind="review.round"`（`emit_review_round()`，同样带 `outcome_reason` 字段）。若未来 change 照搬 `verify-tests-rerun` 的 `kind: "phase.exit"` 范式给 `codex-failed`，计数会继续是 0——这正是编排者最初给出的补充材料里的错误假设，本次盘问予以纠正。
2. **`archive-failed` 的真实失败 reason 集合实测约 10 种**：`git-missing`/`commit-chain-broken`/`openspec-missing`/`openspec-subprocess-failed`/`openspec-validate-failed`/`openspec-archive-failed`/`openspec-archive-aborted`/`git-add-failed`/`git-commit-failed`/`git-head-failed`（`src/kapi/pipeline.py` 约 1505/1512/1565/1572/1627/1634/1694/1701 行一带）。编排者最初的补充材料只点名其中 3 种（`openspec-archive-aborted`/`openspec-validate-failed`/`commit-chain-broken`），遗漏了实测触发 11 次、非零的 `git-commit-failed` 等 6-7 种。若后续 change 只覆盖点名的 3 种就切换 `kind`，会产生"新的、更隐蔽的系统性低估"——表面上换了观测面、计数从 0 变成非零，但仍然远低于真实值，比现状更难察觉。
3. 二者与 `implementer-failed`/`fixer-failed` 共同的机械原因：精确映射需要 `cage_stats()` 支持"一字段多值析取"（`codex-failed`/`archive-failed`）或"两字段合取"（`implementer-failed`/`fixer-failed` 需同时约束 `outcome_reason` 与 `phase`，因二者在 `result-line-missing`/`result-missing-keys` 上字面值相同）。这是**确定性代码改动**，不属于"只改 `_CAGE_DEFS` 数据"的最小改法，与本 change「零机制改动」的性质冲突，故整体推后。

**当前状态声明**：这四根笼子的 `_CAGE_DEFS` `kind`/`filter_field` 本次 **不变**（仍是 `auto_decide.decision` + `trigger`），其计数**当前系统性低估、不可作为删除依据**——由本 change 新增的 `retained` 排除标注兜住（见下）。精确映射（含是否需要扩展 `cage_stats()` 过滤能力）留给后续 change，Open Question #1/#2/#3 的裁决内容将直接作为该 change 的输入。

## 零计数语义的澄清

`deletion_candidates` 的语义是**"有充分观测证据表明该笼子不再需要"**，不是"该笼子在当前配置下计数恰好为 0"。这两者在 `_CAGE_DEFS` 观测面失配时会分道扬镳——零计数可能来自两种完全不同的根因：

- **真实未触发**：该笼子守护的故障类在观察窗口内确实没发生过（例如 `verify-tests-rerun` 90d/11run 零触发，是"上游健康"的证据）。
- **观测缺失**：该笼子映射的 `kind`/`trigger`/`filter_field` 本就不是真实事件落盘的地方，故障其实发生了，只是没被数进去（本 change 修复的核心问题）。

只有前者才构成"可安全删除"的证据；后者是仪表故障，不是笼子冗余的证据。本 change 用 grep 对 `plugins/kapi/commands/kapi-run.md` 做了确定性核实，排除理由只有一类，MUST NOT 与"零计数即可信"的普通笼子混为一谈：

- **B 类（观测面错配）**：`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 在该编排文件中**确有**真实字面调用（grep 复核分别为 2/2/3/4 处非零，第 844/728/765 行一带的无条件转发规则即调用来源），但当前 `auto_decide.decision` 观测面只能数到编排层无条件转发的这一部分，真实失败大量发生在未被该笼子统计的 `phase.exit`/`review.round` 观测面上（如 `archive-failed` 真实约 43 次触发只报 2），是系统性低估而非零触发。

**修正记录（round 2 spec-fix）**：本轮之前曾将 `agent-timeout-exhausted` 一并归入排除集合，经复核该结论有误——`grep -c -- "--trigger agent-timeout-exhausted" plugins/kapi/commands/kapi-run.md` 实际为 4（346/363/551/567 行均为真实调用点，850 行另有一处规则性引用），说明它的当前唯一观测面 `auto_decide.decision` 本身就能捕获真实触发，不属于"从未被观测"。若其计数为 0，代表的是"预算耗尽路径在观察窗口内确实未发生"的真实信号，MUST NOT 归入本 change 的 `retained` 排除集合；也不满足 B 类"确有替代观测面被低估"的条件。`deletion_candidates` 排除集合由此从七根收缩为六根：`stale`/`max-rounds`（当时称"A 类"）+ `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`（B 类）。

**修正记录（round 3 spec-fix，对 round 2 结论的再次纠正）**：round 2 保留的"A 类（`stale`/`max-rounds` 从未被调用）"这一整个论据本身也有误，须再次纠正并作废。此前的排除依据是"`grep -c -- '--trigger stale'`/`'--trigger max-rounds'` 均为 0，故这两个 trigger 从未被编排层实际调用"——但 `plugins/kapi/commands/kapi-run.md` 第 703-712 行的 3d 决策表明确把 `stale`（"3b review 卡死 `stale=true`"）与 `max-rounds`（"3b review 卡死，轮次越上限"）列为合法触发场景，且第 720 行的通用分派调用 `DEC=$(kapi auto-decide --trigger <上表对应值> --seq $SEQ --apply)` 正是这两个场景实际落地调用的地方——`<上表对应值>` 是按表动态代入的占位符，literal grep 匹配不到 `--trigger stale`/`--trigger max-rounds` 字面串，不代表调用路径不存在，只代表"字面 grep 这种核实方法本身对模板化调用点失效"。真实 telemetry 计数为佐证：`stale` 实测 23 次（确凿的非零真实触发，此前的排除论据与这个数字本身直接矛盾却未被发现），`max-rounds` 实测 0 次（review 从未真正跑到轮次上限，是"预算/轮次机制在观察窗口内确实未撞线"的真实信号，不是观测缺失）。

据此：**"A 类（从未被调用）"整个类别作废**，`stale`/`max-rounds` 从 `deletion_candidates` 排除集合中移出，MUST NOT 再对这两根笼子加 `retained`/`retained_reason` 标注——它们此后按 `cage_stats()`/`deletion_candidates` 既有语义正常参与判定：计数非零（如 `stale`）天然不落入 `deletion_candidates`，计数为零（如 `max-rounds`）如实反映"该触发场景未发生过"，属于可信信号，不需要也不应该被排除保护。`deletion_candidates` 排除集合由此从六根进一步收缩为**四根，仅 B 类**：`codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed`。

## 换面不丢信息

D-3 裁决的"整条替换"（`summary-missing`/`commit-not-found` 的 `_CAGE_DEFS` 条目直接改字段值，不新增第二条目）不等于丢弃 `auto_decide.decision` 观测面的信息：

- `auto_decide.decision` 事件本身在编排层的 emit 逻辑（`kapi-run.md` 3d 决策点，`kapi auto-decide --trigger summary-missing|commit-not-found`）本次 **不做任何改动**，事件仍会照常落盘。
- 这些事件仍可用 `kapi telemetry tail --kind auto_decide.decision` 单独查询，其中 `action`/`reason` 等决策语义字段（`phase.exit` 事件没有的信息，例如"这次决策最终是 skip 还是 force-archive"）完整保留，未被删除或覆盖。
- 变的只是 `kapi telemetry cages` 这一个**统计视图**用哪个 `kind` 给 `summary-missing`/`commit-not-found` 计数——从"统计 --auto 决策路径触发次数"换成"统计真实故障发生次数"，二者语义本就不同，`cages` 的用途是后者（判断"这个笼子还有没有用"），换面是让统计口径匹配它真正要回答的问题，不是信息删除。

## 验收口径（对应 D-6）

本 change 落地后，MUST 能用真实事件流验证修复生效。以下口径均为**确定性等式或带明确前置条件的断言**，MUST NOT 出现"约"/"大致"/"量级附近"等不可判定的措辞（round 4 spec-fix 修正）：

1. **计数一致性（精确等式，非近似）**：对同一份事件流、同一统计窗口（两条命令 `--since` 取值相同），定义左边为 `kapi telemetry cages` 对 `summary-missing`（或 `commit-not-found`）给出的计数（即 `cage_stats()` 结果），右边为该事件流该窗口内满足 `kind == "phase.exit"` 且 `outcome_reason == "summary-missing"`（或 `"commit-not-found"`）的事件条数。MUST 断言左边 **==** 右边。pattern-interrogation 实测的 18 次 / 4 次仅作为非规范性背景说明当前数据集下的量级，不作为验收阈值——具体数值随事件流增长而变，不写入断言。
2. **删除候选判定（带前置条件，非"永不"）**：
   - 2a. WHEN 观察窗口内 `runs_observed >= min_runs_threshold` 且 `summary-missing`（或 `commit-not-found`）在新挂载的 `phase.exit` 观测面上的计数 > 0，THEN 该笼子 MUST NOT 出现在 `kapi telemetry cages` 输出的 `deletion_candidates` 中。
   - 2b（互补场景，本 change 论点关键）：WHEN 同一窗口内该计数确实为 0（即该窗口内该笼子对应的真实故障一次都没发生过），THEN 该笼子可以正常出现在 `deletion_candidates` 中——此时零计数是可信证据，不是观测缺失，MUST NOT 对其做人为排除。修复的目标是让"零计数"这个信号本身变得可信，不是让这两根笼子获得永久免删特权。
3. `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 四根笼子 MUST 出现在输出的 `retained` 列表中，即使其计数仍为 0 也 MUST NOT 出现在 `deletion_candidates` 中（这四根是显式、无条件的 `retained` 标注机制，与上面第 2 点针对 `summary-missing`/`commit-not-found` 的"计数驱动"判定是两种不同性质的保护，不可混淆）。`stale`/`max-rounds`/`agent-timeout-exhausted` 均不在本 change 的 `retained` 标注范围内（`stale`/`max-rounds` 经 round 3 复核确认其观测面能捕获真实触发，`agent-timeout-exhausted` 经 round 2 复核同理），三者是否出现在 `deletion_candidates` 一律由其真实计数决定，不作强制断言（`stale` 实测 23 次非零，天然不落入；`max-rounds`/`agent-timeout-exhausted` 计数为 0 时如实落入 `deletion_candidates` 也不视为异常）。

对应确定性验证步骤见 `tasks.md`。
