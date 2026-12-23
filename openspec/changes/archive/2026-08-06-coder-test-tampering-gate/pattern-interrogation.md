# Pattern Interrogation — coder-test-tampering-gate

## Analogs

- `src/kapi/spec_report.py::_verify_regressions` + `_diff_touches_tests`（`_TEST_PATH_RE`）——**核心近似实现**：对 fixer 自报的 `regressions_added` 声明，用 `git diff --name-only prev_commit..commit` 加一条通用启发式正则（路径分段含 `test(s)`/`spec(s)`）判定该轮 diff 是否真的触及了测试文件；声明了但未触及 → `warn`，触及 → `ok`，缺 commit range → `unverifiable`。这正是「确定性 diff 检出 + 与自报字段对照」的既有范式，判据三态（`ok`/`warn`/`unverifiable`）刻意不含"自动拒绝"，是**事后报告**而非**装订前硬闸**。
- `src/kapi/spec_report.py::_verify_categories_scanned` 及其文档字符串引用的、已拆除的 `category_recurrence_after_sweep_claim` 机制——**反面教材级近似实现**：此前存在一条"现场重算复现证据、复现即强制判 `unsubstantiated`"的更强硬轨，因近 14 天触发 856 次、证明"自报口径 vs 现场重算"的确定性对照本身极易假阳，已被主动拆除并把 verdict 收窄为 `ok`/`warn`/`unverifiable` 三态。这是本 change 设计"检出准确率边界"时必须正面回应的先例。
- `src/kapi/pipeline.py::record_implement` / `record_fix`（1822-2000 行区、2002-2130+ 行区）——candidate 落点本体：已持有 `commit`（经 `git cat-file -e` 存在性核验 + `git merge-base --is-ancestor commit HEAD` 祖先链核验），并在 `_do_phase_exit(status="done")` 之前跑一段"tests=pass 自报硬轨"的真实复跑（`_should_rerun_tests` + `_verify.run_tests_result`），复跑失败则整个 record 走失败态 `_do_phase_exit(status="failed", ...)` 并拒绝装订。这是"diff/repo 状态确定性核验，未过则拒绝装订"的既有形态，与本 change 要加的门同构。
- `src/kapi/pipeline.py::RESULT_REQUIRED_KEYS["fix"]`（1734-1751 行）与 `templates.py` 里 fix RESULT 行模板——`categories_scanned` / `regressions_added` 是既有的"fixer 结构化自报 csv 字段"范式：写入 RESULT 行 → `_do_phase_exit` 落 `events.jsonl` 的 `fix.done` 事件 → `lessons.py::extract` 逐轮提炼 → `spec_report.py` 做确定性核验。是"申报字段复用 RESULT 行既有槽位"这条路线的完整参考实现。
- `src/kapi/spec_pipeline.py::_scope_guard_violation` + `_write_pre_head_marker`（340-379 行）——另一种确定性 diff/repo-状态检出范式：装订前先用 `git status --porcelain` 扫越界路径，再用落盘的 pre-head marker 比对当前 HEAD 是否意外产生新 commit；不通过即返回 `{"error": ...}` 拒绝装订。展示了"用文件系统 marker 记基线、record 时重新计算比对"的落盘协议，可作为"检出既有测试被删除/弱化"时"基线 commit 从哪来"的备选实现路线。
- `src/kapi/verify.py::run_tests` / `run_routing`（154-200 行、501-531 行）——`kapi verify <subcmd>` 的既有形态：独立子命令、不碰 `state.json` / phase 生命周期，只对 repo_root 现状做确定性检查并按 `ok` 布尔值定退出码（0/1/3）。是"新增独立 `kapi verify` 子命令而非嵌进 record"这条路线的参考实现。
- `openspec/specs/coder-no-stub-guardrails/spec.md` + `src/kapi/focus.py::STUB_AND_TEST_TAMPERING_BLOCKING`（188-193 行）——本 change 要在其上"新增确定性层"的既有 prompt 层判据单一来源；两条 Requirement 全部落在渲染文案层（coder 契约 Guardrails 文案 + reviewer focus 判据文案），没有任何一行代码读 diff 判定。

## Assumptions

- 检出与申报核验的落点最可能是 `record_implement` / `record_fix` 内部（复用已核验过存在性与祖先链的 `commit`），而非独立 `kapi verify` 子命令——因为 `run_tests_result` 的复跑硬轨已经证明"record 内嵌入一段真实检查、未过则整体拒绝装订"这条路径在本仓库是被信任的既有形态；但这需在 design 中与"独立 verify 子命令"路线对比论证，不预先敲定（见 Open Question）。
- 检出的 commit range 复用 `_diff_touches_tests` 已验证过的 `prev_commit..commit` 取法（`record_implement` 用 `entry.get("base")`/首次 commit，`record_fix` 用上一阶段 commit），不新造一套 range 解析逻辑。
- "既有测试"的候选集合复用 `_TEST_PATH_RE` 同款通用启发式（路径分段含 `test(s)`/`spec(s)`），不新增语言专属的测试文件识别规则；本仓库测试栈是 pytest（`tests/test_*.py`），检出实现的首要（也可能是唯一）目标语言是 Python。
- 「测试函数净减少」与「新增 skip/xfail 标记」两类信号可用纯文本/AST 层面对旧版本（`git show prev_commit:<path>`）与新版本文件做函数名集合差集 + 装饰器扫描来确定性检出，误报率低；「断言被放宽」（`==`→`in`/`>=`、`assertEqual`→`assertIn`）用行级正则或简单 AST 节点比对，误报率显著更高（重构中合法收紧/放宽写法、变量重命名都可能触发同一正则）——本 change MUST 在 design 中明确对这类高误报模式采取"仅提示需申报"而非"未申报即硬拒绝"的差异化策略，或干脆将其排除出 v1 检出范围。
- 申报字段复用既有 RESULT 行槽位（如扩展 `notes` 语义，或比照 `categories_scanned`/`regressions_added` 新增一个同构 csv 字段）比引入全新契约层（如独立 json 文件）更贴合"这与 spec_pipeline 既有的『kapi 只读 gate 的 ok/rule_hits 两个键』边界一致"的用户原话，但新增 RESULT 必需键会牵动 `RESULT_REQUIRED_KEYS`、`templates.py`、`spec-writer/spec.md`（158 行断言了 `RESULT_REQUIRED_KEYS["fix"]` 的精确 key 集合）等多处既有契约点，属于本 change 范围内但需要在 design 里显式列出改动半径的一环。
- 违规产生的后果（装订失败 vs 仅记录 warn）与既有 `_verify_categories_scanned`/`_verify_regressions` 的"三态、不硬拒绝"先例存在张力——本 change 用户原文明确要求"有未申报项即 violation，装订失败"，即本次要的是比既有 spec_report 核验更强的硬门（拒绝装订而非仅报告），这与"prompt 层已被证明无效，需要硬轨"的动机一致，但也意味着必须比 category_recurrence 更谨慎地控制误报（因为拒绝装订比仅报告 warn 代价高得多）。

## Open Questions

- 检出触发"装订失败"的范围边界：是否所有四类信号（测试函数净减少 / 新增 skip-xfail / 断言被移除 / 断言被放宽）一旦检出且未申报就一律硬拒绝装订，还是只有前两类（函数净减少、新增 skip/xfail——高置信度、低误报）走硬拒绝，后两类（断言被移除/放宽——高误报风险，如上 Assumptions 所述）降级为"检出但仅要求申报存在性、不做语义精确匹配"甚至排除出 v1？这是范围收缩与检出精度之间的直接取舍，请裁决。
- 申报字段落点：新增一个 RESULT 必需键（需同步改 `RESULT_REQUIRED_KEYS`、`templates.py`、coder agent 契约、`spec-writer/spec.md` 里对 key 集合的精确断言等多处）、还是复用/扩展 `categories_scanned`/`regressions_added` 现有语义（如把"申报理由"塞进已有的某个 csv 字段的一个子格式）？前者改动半径更大但语义清晰，后者改动小但可能让既有字段语义变得混杂。
- 硬门落点：嵌入 `record_implement`/`record_fix`（commit 已存在、已过祖先链核验之后，装订前的最后一道检查——与 `_should_rerun_tests` 同构）、还是新增独立 `kapi verify tampering` 子命令（复用 `verify.py::run_tests`/`run_routing` 的独立子命令形态，由主 session 在 record 前显式调用一次）？前者的语义后果是"违规时 commit 已经产生（副作用已发生），本轮 record 失败但代码仍留在 run 分支上，需要下一轮 fixer 收拾"，与今天 `commit-not-found`/`rerun-tests-failed` 失败路径完全同构；后者可能让主 session 编排多一步显式调用、但检查与 record 的失败态耦合更松。请裁决采用哪一种，抑或两者都要（verify 子命令做独立探测能力，record 内部调用它做硬门）。
- 基线 commit 该钉在哪：`_diff_touches_tests` 现有先例用的是"上一轮→本轮"局部 diff（`prev_commit..commit`），但测试弱化一旦在某一轮发生、后续轮次若不再改动同一测试文件，局部 diff 就再也检测不到（因为下一轮的 range 起点已经是"已被弱化"的状态）。本 change 的检出基线应钉在"整个 change 开始前的原始 HEAD"（即 `entry.get("base")`，跨轮次累积对比），还是维持逐轮局部 diff（成本更低但会漏检"仅在某一轮内发生、之后未被继续改动"的弱化）？请裁决。


## User Decisions (Interactive)

### 前置约束：category_recurrence 前车之鉴（本轮所有裁决的共同前提）

盘问指出仓库里已有一个结构同类物 `category_recurrence_after_sweep_claim`：同样是「diff 对 coder 自报的核对」，14 天触发 856 次、误报率高，**已于 2026-08-05 由 change-wall-clock-budget 拆除**。本 change MUST NOT 重蹈其覆辙。

它失败的具体原因是**判定信号本身不可靠**（"某类别是否已被清扫"没有确定性判据，只能靠 LLM 自报再由启发式核对）。本 change 因此把范围收紧到**语法层面确定可判、误报接近零**的信号，宁可覆盖不全，也不要制造第二个噪音源。

盘问同时指出既有 `spec_report.py::_verify_regressions` / `_diff_touches_tests` 已做类似核对但只 warn 不阻断——本 change MUST 在 design 中说明与它的关系（互补还是取代），MUST NOT 制造两套并行且判定不一致的机制。

### D-1 — 只对三类高置信信号硬阻断；断言语义放宽不进硬门

**裁决：硬门只覆盖以下三类确定性信号**（均为语法层面可判、无需理解断言语义）：

1. **既有测试文件中测试函数净减少**（函数被删除或改名消失）
2. **新增 skip / xfail 标记**（作用于既有测试）
3. **仍然存在的既有测试函数体内，assert 语句净减少**（覆盖点被移除）

**明确排除**：断言被"放宽"的语义识别（如 `==` 改为 `in` / `>=` / 子集判断、`assertEqual` 改为 `assertIn`），以及"改写期望值以接受当前行为"。前者语法可见但误报率高（合法重构常改断言形态），后者根本无语法信号。这两类 MUST 继续由 review 兜底（2026-08-05 的三次事件中，review 三次全部抓到，说明语义层是有效的）。

**如实承认覆盖率**：以 2026-08-05 的三次真实事件校准，本硬门只能确定性覆盖其中第二次（批量删测）；第一次（`==` 改子集）与第三次（改写期望值）仍只能靠 review。design MUST 如实写明这一覆盖边界，MUST NOT 宣称硬门能覆盖全部测试篡改。

理由：宁可确定性地覆盖 1/3 且零误报，也不要为覆盖 3/3 而引入高误报机制——那正是 `category_recurrence` 的死法。

### D-2 — 申报字段：新增结构化 key，且仅在检出候选时才必填

**裁决：新增一个 RESULT 结构化 key（命名由 write 轮按既有风格定），MUST NOT 把申报塞进 `notes` 自由文本。**

**条件必填**：仅当门检出候选集非空时才要求该 key；候选集为空时 MUST NOT 要求 coder 提供，避免给每次装订都加负担（这是与 `category_recurrence` 的关键差异之一——后者是无条件自报）。

**交互形态**：候选集非空且申报缺失/不全时，装订 MUST 以结构化错误拒绝，并在错误载荷里**列出未申报的具体候选项**（文件 + 测试函数名），使 coder 能据此补齐重交。MUST NOT 只回一句笼统的失败原因。

**申报粒度**：每个候选项一条，至少含「哪个测试」「为何不再适用」「替代覆盖是什么」三要素；kapi **只校验三要素存在**，MUST NOT 校验其内容是否成立（语义判断属 review）。

### D-3 — 落点：复用 `record_implement` / `record_fix`，不新增 verify 子命令

**裁决：门放在既有的 `src/kapi/coder.py::record_implement` / `record_fix` 内部。**

理由：这两处已持有 commit、已做 commit 存在性核验、已有 `_should_rerun_tests` 的「检查失败即拒绝装订」先例，形态完全同构。装订被拒即意味着该轮不会进入 review/archive，**违规时不产生下游副作用**——这比"独立子命令由编排层主动调用"强，因为后者依赖编排层记得调用（2026-08-05 的 `--phase` 漏传事件已证明编排层的调用约束不可靠）。

MUST NOT 新增 `kapi verify` 子命令，MUST NOT 要求 `kapi-run.md` 新增调用点。

### D-4 — 基线：本轮 phase 自身的 commit 区间，不跨轮累计

**裁决：检出基线为本轮 phase 的 commit 区间**（该 phase 进入时记录的基线 → 本次 commit），复用既有基线机制（范式参照 `pipeline.py::_scope_guard_violation` 的基线 HEAD marker）。

理由：每轮 coder 只需为**本轮自己的改动**申报。若用整个 change 的原始 HEAD 作基线，前几轮已申报并经 review 放行的删测会在后续每一轮重复触发，制造递增噪音——这又是 `category_recurrence` 式的失败模式。

### D-5（补充裁决）— 与既有 `_verify_regressions` 的关系

**裁决：本 change MUST NOT 改动或取代 `spec_report.py::_verify_regressions` / `_diff_touches_tests` 的既有 warn 行为**，二者关系在 design 中显式说明为「互补」：既有机制核对的是 `regressions_added` 自报是否有对应 diff（正向：声称加了测试是否真加了），本 change 检出的是既有测试被删/弱化（反向：删了测试是否申报了）。方向相反、不重叠。

若 write 轮发现二者判定逻辑可复用同一份 test 文件识别启发式，MUST 复用而非重写，但 MUST NOT 因此改变既有机制的 warn 语义。
