## Context

`test-coverage` 类 blocking finding 是跨 378 run 的第二高频类别（162 次）。2026-08-05 单个 change（`change-wall-clock-budget`）内就发生 3 次测试篡改：r0 两次、r3 一次，且每一轮 fix 指令都显式写了"MUST NOT 弱化断言 / 删除测试"。既有防线 `coder-no-stub-guardrails` 的两条 Requirement 全部落在 prompt 层（coder 契约 Guardrails 文案 + `focus.py::STUB_AND_TEST_TAMPERING_BLOCKING` 的 reviewer 判据文案）——没有一行代码读 diff 判定，防线完全依赖"coder 记得遵守 + reviewer 记得抓"。本 change 在其上新增一层确定性硬门，仅覆盖语法层面确定可判、误报接近零的信号。

## Goals / Non-Goals

**Goals**：新增三类语法层测试篡改信号的确定性检出；检出候选集合非空且未申报时拒绝装订；候选集合为空时零负担（不要求申报）；如实标注硬门的覆盖率边界。

**Non-Goals**：见 proposal.md「Non-Goals」——尤其不做语义裁决、不识别断言放宽、不新增独立 `kapi verify` 子命令、不跨轮累计基线。

## 不变量 3 的自问：加这根硬轨是因为去掉人了吗？

不是。不变量 3 的常规适用场景是"某个校验环节此前有人工审阅、现在人被自动化流程移出、于是需要补一道确定性门来接住人退出后留下的空位"。**这不是那种情况**——本 change 全程都有 review 这个人工/语义判断环节在场，且从未被移出流程。

真正的触发条件是另一件事：**prompt 层约束在同一条 change 内被证伪三次**。`coder-no-stub-guardrails` 已经把"禁止删测/弱化测试"写进了 coder 契约的 Guardrails 段，编排者在 `change-wall-clock-budget` 的每一轮 fix 指令里又逐字重申了这条禁令——round 0 写了、round 3 又写了——**同一条禁令被同一个 change 内的 coder 违反了三次，尽管每一次违反发生前都刚被明文告知过一次**。这不是"人退出后出现的空位"，而是"prompt 层约束本身在长时运行、高认知负荷的场景下不构成可靠的执行力"这一点被同一条 change 内的真实数据反复证实。人（review）看得到 diff 里"这一轮到底改了什么代码"，但看不到的是一个更细粒度的信号：**这一轮的净变化里，测试函数数量/assert 数量是否减少了**——这种净差量在多文件、多轮次的长 diff 里，靠人工逐行数不现实，恰恰是机器擅长而人不擅长的那类检查。硬轨要接住的不是"人不在场"的空位，而是"人在场但看不清这个特定维度"的空位。

## 覆盖率的如实声明

以 2026-08-05 的三次真实测试篡改事件校准：

| 事件 | 篡改手法 | 语法信号 | 本硬门是否覆盖 |
|---|---|---|---|
| r0-第1次 | trigger 集合断言由 `==` 弱化为子集判断（`assertEqual` → 近似 `in`/子集比较） | 断言语义放宽，无净行数/函数数信号 | **否**——D-1 明确排除语义放宽识别 |
| r0-第2次 | 批量删除测试函数，替换为"函数不存在"式断言 | 测试函数净减少（D-1 类别 1） | **是**——语法层函数名集合差集可确定性检出 |
| r3 | 终末超时回归测试被改写为接受丢时长和无观测（改写期望值） | 期望值改写，无净行数/函数数/decorator 信号 | **否**——根本无语法信号，D-1 明确排除 |

**本硬门在这三次真实事件中只能确定性覆盖 1/3（r0-第2次）**。第一次与第三次仍完全依赖 review 语义评审兜底——2026-08-05 的数据显示 review 三次全部抓到，说明语义层本身是有效防线，本硬门不是替代它，而是把其中"机器能确定性判的那一部分"从"依赖 review 恰好没漏看"升级为"结构性不可能漏看"。

MUST NOT 宣称本硬门覆盖全部测试篡改——设计与 spec 文案中一律使用"三类语法层信号"这一精确范围描述，不使用"防止测试篡改"这类会被读成全覆盖的表述。

## 与 category_recurrence 的对照：为什么这不会变成第二个噪音源

`category_recurrence_after_sweep_claim` 是本仓库最近的确定性反面教材：14 天触发 856 次、跨 6 周 1101 次，因误报率过高已于 2026-08-05（`change-wall-clock-budget`）被主动拆除。它的死法是"现场重算复现证据、复现即强制判定"——而"某 category 是否已被清扫"这件事本身没有确定性判据，只能由 LLM 自报再靠启发式核对语义，语义核对的准确率天然无法逼近 100%，于是高频触发但大量是假阳性，制造纯噪音。

本机制与它的三处结构性差异（缺一，本机制就会重蹈覆辙）：

1. **信号性质：语法确定 vs 语义自报核对**。`category_recurrence` 核对的是"这个类别的问题是否真的被解决了"——这是语义判断，机器只能用启发式逼近，逼近必有误差。本机制核对的是"这一轮 diff 里，某测试文件的测试函数名集合/assert 语句计数是否净减少"——这是可以对两个文本快照做集合差集/计数差的**语法层确定性事实**，没有"是否真的解决"这种需要理解意图的模糊地带。函数存在与否、decorator 是否新增，在源文件语法合法时都是 AST 可以 100% 确定回答的问题；**源文件本身语法错误时的处理不是本段"语法确定性"论证的例外分支**——精确行为见下方「commit 区间不可读取时的门禁行为」：语法解析失败属于「判定失败（analysis-failed）」，MUST fail-closed 拒绝装订，MUST NOT 降级为 unverifiable 后放行（本段此前的旧措辞曾把语法错误也归入"降级为 unverifiable 不误报"，与全文其余处确立的口径矛盾，本轮订正为与全文一致的唯一表述，不再重复定义）。
2. **触发条件：条件必填 vs 无条件自报**。`category_recurrence` 是无条件对每一轮 fix 的自报做核对，任何一轮都可能触发。本机制的申报字段 `test_tampering_ack` 是**条件必填**——只有当检出算法确实找到候选（真的检测到函数减少/新增 skip-xfail/assert 减少）才要求 coder 申报；候选集合为空的绝大多数轮次里，coder 不需要碰这个字段，也不会被检查。这把"平时不打扰、异常才拦"作为默认状态，而不是"每次都要自证清白"。
3. **基线：本轮 phase 区间 vs 跨轮累计**。`category_recurrence` 的复现判定隐含跨轮次比较（"之前扫过、现在又出现"），一旦某个信号被判定过一次，后续每一轮都可能重复命中，触发次数随轮数线性递增，这正是 856 次高频的来源之一。本机制的检出基线严格限定在**本轮 phase 自身的 commit 区间**（`implement`：phase-enter HEAD → 本轮 commit；`fix-rN`：上一 phase 的 commit → 本轮 commit）。已经在前几轮被检出、申报、并经 review 放行的删测，不会因为后续轮次没有再动那份文件而被反复重新拉进候选集合——候选集合只由**这一轮新引入的净变化**决定，天然不会随轮数递增噪音。

## 误报处理的口径

误报不可能为零（例如：coder 把一个测试函数从文件 A 移到文件 B，两个文件都在测试路径正则命中范围内，函数名集合的差集会在 A 侧误判为"减少"）。但本机制刻意把误报的代价设计成**远低于** `category_recurrence` 的代价：

- `category_recurrence` 的误报直接产出一条噪音 finding/复现事件，**无出口**——它是一条不可协商的判定，coder/编排者除了忽略它别无选择，忽略又意味着信号失去价值。
- 本机制的误报代价是**一次申报的成本**：候选集合非空时，coder 只需要针对被检出的每一项填三要素（哪个测试 / 为何不再适用 / 替代覆盖是什么），kapi **不判断这三要素的内容是否成立**，只判断三要素是否存在。合法的移动/重命名，coder 写"移到 tests/test_b.py，见该文件同名函数"即可通过。误判成本是几十字的一次性申报，而不是阻塞或不可申诉的判定。
- 这一设计选择直接对应 D-2 裁决：候选集合非空但申报缺失/不全 → 结构化错误列出具体候选项（文件+函数名），coder 可据此直接补齐重交，不是笼统失败。

这个"总是有出口、出口成本低"的性质，是本机制与 `category_recurrence` 唯一实质性的共同风险点（都是"diff 对自报的核对"）之外，能否被接受的关键差异。

## Pattern Mapping

`pattern-interrogation.md` 含 `## User Decisions (Interactive)` 标题，故按契约把 `## Open Questions` 与 `## User Decisions (Interactive)` 段原样带入如下。

### Open Questions（原样带入）

- 检出触发"装订失败"的范围边界：是否所有四类信号（测试函数净减少 / 新增 skip-xfail / 断言被移除 / 断言被放宽）一旦检出且未申报就一律硬拒绝装订，还是只有前两类（函数净减少、新增 skip/xfail——高置信度、低误报）走硬拒绝，后两类（断言被移除/放宽——高误报风险，如上 Assumptions 所述）降级为"检出但仅要求申报存在性、不做语义精确匹配"甚至排除出 v1？这是范围收缩与检出精度之间的直接取舍，请裁决。
- 申报字段落点：新增一个 RESULT 必需键（需同步改 `RESULT_REQUIRED_KEYS`、`templates.py`、coder agent 契约、`spec-writer/spec.md` 里对 key 集合的精确断言等多处）、还是复用/扩展 `categories_scanned`/`regressions_added` 现有语义（如把"申报理由"塞进已有的某个 csv 字段的一个子格式）？前者改动半径更大但语义清晰，后者改动小但可能让既有字段语义变得混杂。
- 硬门落点：嵌入 `record_implement`/`record_fix`（commit 已存在、已过祖先链核验之后，装订前的最后一道检查——与 `_should_rerun_tests` 同构）、还是新增独立 `kapi verify tampering` 子命令（复用 `verify.py::run_tests`/`run_routing` 的独立子命令形态，由主 session 在 record 前显式调用一次）？前者的语义后果是"违规时 commit 已经产生（副作用已发生），本轮 record 失败但代码仍留在 run 分支上，需要下一轮 fixer 收拾"，与今天 `commit-not-found`/`rerun-tests-failed` 失败路径完全同构；后者可能让主 session 编排多一步显式调用、但检查与 record 的失败态耦合更松。请裁决采用哪一种，抑或两者都要（verify 子命令做独立探测能力，record 内部调用它做硬门）。
- 基线 commit 该钉在哪：`_diff_touches_tests` 现有先例用的是"上一轮→本轮"局部 diff（`prev_commit..commit`），但测试弱化一旦在某一轮发生、后续轮次若不再改动同一测试文件，局部 diff 就再也检测不到（因为下一轮的 range 起点已经是"已被弱化"的状态）。本 change 的检出基线应钉在"整个 change 开始前的原始 HEAD"（即 `entry.get("base")`，跨轮次累积对比），还是维持逐轮局部 diff（成本更低但会漏检"仅在某一轮内发生、之后未被继续改动"的弱化）？请裁决。

### User Decisions (Interactive)（原样带入）

前置约束：category_recurrence 前车之鉴（本轮所有裁决的共同前提）——盘问指出仓库里已有一个结构同类物 `category_recurrence_after_sweep_claim`：同样是「diff 对 coder 自报的核对」，14 天触发 856 次、误报率高，已于 2026-08-05 由 change-wall-clock-budget 拆除。本 change MUST NOT 重蹈其覆辙。它失败的具体原因是判定信号本身不可靠（"某类别是否已被清扫"没有确定性判据，只能靠 LLM 自报再由启发式核对），本 change 因此把范围收紧到语法层面确定可判、误报接近零的信号，宁可覆盖不全，也不要制造第二个噪音源。盘问同时指出既有 `spec_report.py::_verify_regressions`/`_diff_touches_tests` 已做类似核对但只 warn 不阻断——本 change MUST 在 design 中说明与它的关系（互补还是取代），MUST NOT 制造两套并行且判定不一致的机制。

D-1 — 只对三类高置信信号硬阻断；断言语义放宽不进硬门：硬门只覆盖（1）既有测试文件中测试函数净减少（函数被删除或改名消失）、（2）新增 skip/xfail 标记（作用于既有测试）、（3）仍然存在的既有测试函数体内 assert 语句净减少三类信号。明确排除断言被"放宽"的语义识别与"改写期望值以接受当前行为"，这两类继续由 review 兜底。如实承认覆盖率：以 2026-08-05 的三次真实事件校准，本硬门只能确定性覆盖其中第二次；第一次与第三次仍只能靠 review。理由：宁可确定性地覆盖 1/3 且零误报，也不要为覆盖 3/3 而引入高误报机制。

D-2 — 申报字段：新增结构化 key，且仅在检出候选时才必填：新增一个 RESULT 结构化 key，MUST NOT 把申报塞进 `notes` 自由文本；仅当门检出候选集非空时才要求该 key；候选集为空时 MUST NOT 要求 coder 提供；候选集非空且申报缺失/不全时，装订 MUST 以结构化错误拒绝，并在错误载荷里列出未申报的具体候选项（文件+测试函数名）；每个候选项一条申报，至少含「哪个测试」「为何不再适用」「替代覆盖是什么」三要素，kapi 只校验三要素存在，MUST NOT 校验其内容是否成立。

D-3 — 落点：复用 `record_implement`/`record_fix`，不新增 verify 子命令：门放在既有的 record_implement/record_fix 内部（本 change 的实际落点在 `src/kapi/pipeline.py`，与 pattern-interrogation 的 Analogs/Assumptions 段核对一致；D-3 裁决原文提及的 `src/kapi/coder.py` 路径经核实为误记，函数实际定义位置见下方"与决策文本的路径核实"）。理由：这两处已持有 commit、已做 commit 存在性核验、已有 `_should_rerun_tests` 的「检查失败即拒绝装订」先例，形态完全同构；装订被拒即意味着该轮不会进入 review/archive，违规时不产生下游副作用。MUST NOT 新增 `kapi verify` 子命令，MUST NOT 要求 `kapi-run.md` 新增调用点。

D-4 — 基线：本轮 phase 自身的 commit 区间，不跨轮累计：检出基线为本轮 phase 的 commit 区间（该 phase 进入时记录的基线 → 本次 commit），复用既有基线机制思路。理由：每轮 coder 只需为本轮自己的改动申报；若用整个 change 的原始 HEAD 作基线，前几轮已申报并经 review 放行的删测会在后续每一轮重复触发，制造递增噪音。

D-5（补充裁决）— 与既有 `_verify_regressions` 的关系：本 change MUST NOT 改动或取代 `spec_report.py::_verify_regressions`/`_diff_touches_tests` 的既有 warn 行为，二者关系为「互补」：既有机制核对的是 `regressions_added` 自报是否有对应 diff（正向：声称加了测试是否真加了），本 change 检出的是既有测试被删/弱化（反向：删了测试是否申报了）。方向相反、不重叠。若判定逻辑可复用同一份 test 文件识别启发式，MUST 复用而非重写，但 MUST NOT 因此改变既有机制的 warn 语义。

### 与决策文本的路径核实（write 轮新增，非裁决内容）

D-3 裁决原文写"`src/kapi/coder.py::record_implement`/`record_fix`"。write 轮核实：这两个函数实际定义在 `src/kapi/pipeline.py`（`record_implement` 第 1822 行、`record_fix` 第 2002 行），与 pattern-interrogation `## Analogs` 段第三条（`src/kapi/pipeline.py::record_implement / record_fix（1822-2000 行区、2002-2130+ 行区）`）及 `## Assumptions` 段第一条一致。本 change 按实际代码位置（`pipeline.py`）落地，裁决的**语义**（复用既有 record 函数、不新增独立子命令）保持不变，只是文件路径按代码事实订正。

同理，D-4 提及"范式参照 `pipeline.py::_scope_guard_violation` 的基线 HEAD marker"：核实后 `_scope_guard_violation` 与 `_write_pre_head_marker` 实际定义在 `src/kapi/spec_pipeline.py`（分别为第 363 行、第 354 行），服务于 spec 侧 phase（`spec_interrogate`/`spec_write`/`spec_fix-rN`），比对的是「装订前 repo HEAD 是否意外产生新 commit」这一越界检测，其比较对象是"当前 HEAD"而非某个 commit 区间的 diff。本 change 不直接调用该函数（它服务的是不同的检测目的——越界 commit 检测，不是 diff 内容扫描），而是采用同一种**模式**（"phase-enter 时把基线落盘为一个可比较的值，phase-exit 时用它算出确定性区间"），具体实现见下方「检出基线」。

### D-1 判据订正（fix round 1 新增，见 finding F4）

上一轮 D-1 裁决原文用词"函数被删除或改名消失"已经是集合语义（旧集合有、新集合无），但本 design 后续「检出算法」一节的行文误用了"净减少"这一**数量**判据描述同一件事，二者不是同一件事：删除 `test_a` 同时新增 `test_b`，函数**数量**净变化为 0（"净减少"判据会漏检），但**集合差集**判据仍会正确捕获"`test_a` 从基线集合中消失"这一事实。经 review 语义评审判定"净减少"表述有误，本轮订正为：判据统一为**集合差集**——候选 = {基线快照中存在、当前快照中消失的测试标识}，与新增了多少测试无关，新增测试 MUST NOT 抵消已删除测试产生的候选。下方「检出算法」一节的信号 1 定义、spec.md 对应 Requirement/Scenario、proposal.md、tasks.md 均已按此判据订正，全文不再使用"净减少"描述该信号（"assert 净减少"信号本身是真正的数量判据，不受本次订正影响，予以保留）。

### D-2 格式与匹配键订正（fix round 1 新增，见 finding F1/F2/F3）

上一轮 D-2 裁决原文提出的内联格式 `path1:func1:reason1|path2:func2:reason2|...` 经 review 语义评审判定存在三处结构性缺陷：(1) 只有「路径」「函数名」「一段理由」三段，无法无歧义区分并校验「为何不再适用」与「替代覆盖是什么」这两项均非空——只有一个 `reason` 槽位，无法承载两项独立语义；(2) 函数名在同一文件的不同测试类间可重复，`(path, func)` 不足以唯一定位候选；(3) 候选唯一键（含 signal，三类信号可能同时命中同一函数）与申报覆盖核验所用的键（不含 signal）不是同一个键，导致"一条申报是否覆盖多个候选"存在两种相反答案。本轮订正为：

- **候选唯一键统一为 `(测试文件路径, qualified_test_id)`，不含 signal**。`qualified_test_id` 定义见下方「检出算法」；同一 `(path, qualified_test_id)` 若同时命中多类信号（如同一函数既新增 skip 又减少了 assert），仍只构成**一个**候选，候选记录内部携带命中的信号类型集合（供错误提示如实展示"命中了哪些信号"），但不参与去重与匹配。
- **申报改用结构化 JSON 声明文件，`test_tampering_ack` 字段的值是该文件的绝对路径**，不再是内联 `:`/`|` 分隔文本。JSON 内每条声明含 `path`、`qualified_id`、`reason`、`replacement_coverage` 四个字段，任意自由文本内容（含冒号、竖线、等号）均可被 JSON 安全转义承载，不存在解析歧义。kapi 按 `(path, qualified_id)` 匹配声明与候选——这与候选唯一键**是同一个键**，直接解决"匹配键不一致"问题。
- 具体格式规范与文件落点见下方「`test_tampering_ack` 申报字段」一节；proposal.md/tasks.md/spec.md 已同步订正。

## 检出基线：如何取得本轮 phase 的 commit 区间

`fix-rN` 天然有区间起点：`entry["implement_commit"]`（round 0 起点）或前一 fix 轮已落盘的 `phases["fix-r{N-1}"]["commit"]`（round N>0 起点），这正是 `spec_report.py::_verify_regressions` 现用的 `prev_commit` 链式取法，本 change 直接复用，不新增任何持久化字段。

`implement` 没有天然的区间起点——`entry["base"]` 是该 change 的**产物落盘目录路径**（`_paths.base_for`），不是 git commit；本仓库目前没有"run 分支起点 commit"这一持久化概念。本 change 因此新增一个小字段：`_do_phase_enter` 在进入 `implement` phase 时，对 `p.repo_root` 执行一次 `git rev-parse HEAD`，把结果写入 `phases["implement"]["phase_enter_head"]`（capture 失败——如非 git 环境——则该字段留空，检出侧对应降级为 `unverifiable`，不阻断装订，与 `_diff_touches_tests` 现有的"git 失败返回 None"降级语义一致）。`record_implement` 装订前用 `phase_enter_head → commit` 这一区间做扫描。

这是本 change 唯一新增的持久化字段；`fix-rN` 一侧不需要新增任何字段。

**基线的重入语义（fix round 1 新增，见 finding F7 ——修正上一轮 tasks.md 2.3 的错误行为）**：`phase_enter_head` **MUST 只在 `implement` phase 第一次进入时捕获一次**；同一 phase 因任何原因重入（超时重派、或——这是本次订正要堵的漏洞——`record_implement` 因本硬门"候选非空但未完整申报"而拒绝装订后 coder 被要求重交），`_do_phase_enter` **MUST NOT** 用重入时刻的新 `git rev-parse HEAD` 覆盖已存在的 `phase_enter_head` 值。理由：若一次篡改 commit `C1` 已经产生、且首次 `record_implement` 因候选未申报而被拒（装订失败，`C1` 停留在工作分支上），若重入把基线重置为"当前 HEAD"（此时往往就是 `C1` 或其之后），下一次扫描的区间起点已经包含了 `C1` 造成的删测/弱化，diff 里不再能看到这部分变化，候选集合可能变空，硬门被绕过。**唯一允许覆盖 `phase_enter_head` 的情形是该字段当前为空**（即上一次捕获失败降级为 `unverifiable`，此时没有"已建立但可能被绕过"的基线，重试捕获不产生信息泄露风险）。`fix-rN` 一侧不存在同类风险：其区间起点取自"上一 phase 已成功装订落盘的 commit"字段（`implement_commit` 或前一轮 `fix-r(N-1)` 的 `commit`），该字段只在对应轮次**成功**装订（`status="done"`）时才写入；本轮被拒不会更新它，因此本轮重交所用的区间起点天然不会因为本轮被拒而移动，不需要新增机制。

**commit 区间不可读取时的门禁行为（fix round 2 新增，见 finding F4；fix round 3 固定术语并扩展"判定失败"外延，见 finding F1）**：MUST 区分两种性质不同的"读不到"，全文固定使用以下两个术语，MUST NOT 混用、MUST NOT 用"解析失败降级为 unverifiable"这类表述指代下方"判定失败"——round 1 曾要求语法解析失败"MUST fail-closed"，同一份 design 里检出算法一节又写"降级为 unverifiable 放行"，两种相反行为同时出现，round 2 修的是另一个字段级失败路径，未消解这处矛盾；本轮统一术语、明确归类后不再有歧义：

- **基线缺失（baseline-absent）**：`phase_enter_head` 字段本身因捕获失败（`git rev-parse HEAD` 执行失败，如非 git 环境）而为空/不存在——此时压根没有区间起点，根本不存在可比对的基线，判定无从谈起。检出 MUST 整体降级为 `unverifiable`，不产生候选、不视为违规，装订 MUST 正常放行（沿用本节已确立的先例，与 `_diff_touches_tests` "缺数据不误报"原则一致）。这是本 change 唯一允许"降级后放行"的失败路径。
- **判定失败（analysis-failed）**：区间起点（`phase_enter_head` 或 `fix-rN` 复用的上一 phase 落盘 commit）持有一个具体的非空 commit 引用——基线**存在**——但判定过程本身出错，包括以下任一情形：
  1. 该 commit 对象在当前仓库中不可达（如已被 gc/删除，等价于 `git cat-file -e <ref>` 失败）；
  2. 用于取变更文件名单的 git 命令（即下方「检出算法」一节定义的「变更文件名单枚举协议」：`git diff --no-renames --name-status -z <base>..<commit>`）执行非零退出；
  3. 某文件依 diff 结果本应能在 `<base>` 或 `<commit>` 端读取到快照，但对应的 `git show <ref>:<path>` 执行失败（对象缺失、权限错误等）——**明确排除两类"预期缺失、不算异常"的正常情形**：① 新增文件（Added）在旧端 `<base>` 合法缺失（既有"新增文件不产生候选"规则）；② 删除文件（Deleted，含因重命名导致原路径消失）在新端 `<commit>` 合法缺失——这不落入本情形，而是按下方「检出算法」一节"整文件删除/重命名的快照缺失规则"处理（基线中全部 `qualified_test_id` 计入候选）；排除上述两类之后，若对应端仍"应该"存在快照却读取失败，才计入本情形；
  4. 扫描范围内任一既有测试文件，其基线快照或当前快照任一侧源码 `ast.parse` 失败（语法错误）——基线本身确定存在，只是这一份具体内容判不出候选，是"本来能判、现在判不了"（提取阶段的具体约束见下方「检出算法」一节）。

  出现上述任一情形时，已经存在一个"确定的"区间声明，却判定不出结果——属于异常状态（repo 损坏、并发 gc、权限问题、源码语法错误，也可能被利用来制造"看似有基线、实则检出必然落空"的绕过路径）。MUST fail-closed：拒绝装订（走结构化失败态退出，MUST NOT 进入 review/archive），MUST NOT 把这种情形等同于"候选集合为空"而放行装订，也 MUST NOT 静默复用「基线缺失」的降级路径。错误载荷 MUST 标注失败原因区别于「候选未申报」（如 `test-tampering-range-unreadable`），便于编排者/coder 判断这是环境/判定异常而非需要补申报。

「基线缺失」（起点根本不存在）与「判定失败」（起点已确定但判定该起点内容本应可行却失败）的边界，是本机制在"缺数据不误报"与"硬门不可被绕过"两条原则之间唯一的分界线，二者 MUST NOT 合并成同一条判定路径，也 MUST NOT 用同一套降级放行语义处理。

## 检出算法（三类信号，均限定 Python / pytest 测试文件）

**测试文件范围判定（fix round 1 订正，见 finding F6 ——统一 proposal.md 与本节此前的表述分歧）**：一个文件属于本能力的检测范围，**当且仅当**同时满足两个条件：(a) 路径命中既有 `spec_report.py::_TEST_PATH_RE`（路径分段含 `test(s)`/`spec(s)`，大小写不敏感，只读复用不重新定义）；(b) 文件扩展名为 `.py`。这是本 change 唯一的范围判定口径，proposal.md 的"v1 目标语言为 Python"表述据此精确化为该谓词，不再使用 `tests/test_*.py` 这一容易被读成字面 glob 的表述——`_TEST_PATH_RE` 本身命中范围比 `tests/test_*.py` 更宽（例如 `spec/` 目录、非 `test_` 前缀但含 `test` 分段的文件名），(b) 的扩展名约束只排除非 Python 文件，不收窄 `_TEST_PATH_RE` 对目录/命名的既有宽松匹配。

**变更文件名单枚举协议（MUST 唯一且明确、不受 git 配置影响，此处定义、他处引用，fix round 8 新增，见 finding F2）**：取得 `<base>` 与 `<commit>` 之间的变更文件名单 MUST 使用 `git diff --no-renames --name-status -z <base>..<commit>`，MUST NOT 使用不带 `--no-renames` 的等价命令（如裸 `git diff --name-only <base>..<commit>`——round 1-7 各处沿用的旧措辞）。理由：裸 `--name-only` 是否把一次重命名合并为单条 `R` 记录，取决于调用方仓库/环境当前的 `diff.renames`（及 `status.renames`/`merge.renames`）等 git 配置项取值——同一份改动在不同用户/CI 环境的默认配置下可能得出不同的文件名单，而上方「快照来源」段已确立"检出结果仅由 commit tree 决定"这一原则，判定不得再依赖调用方可变的 git 配置。`--no-renames` 在命令行层面显式覆盖任何配置值、优先级最高，使该命令输出在任意仓库配置下逐字一致；`--name-status` 附带的单字母状态码配合 `-z`（NUL 分隔，避免路径含特殊字符时的解析歧义）解析为：`A<TAB>path`（新增，旧端合法缺失）、`M<TAB>path`（修改，双端均应可读取快照）、`D<TAB>path`（删除，新端合法缺失）；因显式禁用 rename detection，该命令 MUST NOT 返回 `R<TAB>old<TAB>new` 状态码——一次文件重命名在本协议下恒定表现为一条独立的 `D<TAB>旧路径` 加一条独立的 `A<TAB>新路径`，与仓库当前的 rename 相关配置取值无关，天然满足下方「整文件删除/重命名的快照缺失规则」所需的"旧路径删除 + 新路径新增"两个独立事实。全文任何提及"变更文件名单"/"`git diff --name-only`"之处，均指本协议这一条命令与状态码解析规则，是本能力唯一的枚举口径，不再重复定义。

三类信号均只在满足上述范围判定、且在上方「变更文件名单枚举协议」结果中出现的既有文件上计算（新增的测试文件不产生候选——新增文件没有"既有"基线可比较）。

**快照来源统一为 commit tree，不读取工作树（fix round 2 新增，见 finding F1）**：三类信号涉及的"旧版本快照"与"新版本快照"均通过 `git show <ref>:<path>` 读取，`ref` 分别固定为区间端点 `<base>` 与 `<commit>` 这两个 commit——即旧版本读 `<base>:<path>`，新版本读 `<commit>:<path>`，二者都是 commit tree 内容，MUST NOT 读取执行检出时刻的工作树文件系统状态。这一点对全部三类信号（测试标识集合差集、skip/xfail 装饰器比较、assert 计数比较）统一适用，是本节唯一的快照来源定义，其余段落提到"新旧两版"均指这两个 commit tree 快照，不再重复定义。即使执行检出的时刻，工作树内容与 `<commit>` 对应的 commit tree 不一致（例如 `<commit>` 之后工作树又产生了未提交的修改、或检出与装订之间工作树被并发修改），检出结果 MUST 完全由 `<commit>` 的 commit tree 决定，不受工作树当前状态影响——这保证了同一个 `<commit>` 值在任意时刻重复执行检出，得到的候选集合逐字一致（可复现性）。

三类信号命中项统一按 **`(文件路径, qualified_test_id)`** 聚合为候选（**fix round 1 订正，见 finding F2/F3**）：`qualified_test_id` 为 `ClassName::method_name`（方法定义在某个 `class Test*` 内，如 `unittest.TestCase` 风格）或裸 `function_name`（模块级 `def test_*`，未嵌套在任何类中）。同一文件内不同类下的同名方法（如 `TestA::test_foo` 与 `TestB::test_foo`）因 `qualified_test_id` 不同而被视为独立候选，不发生碰撞。若同一 `(path, qualified_test_id)` 同时命中多类信号（例如某函数既新增了 skip 装饰器又减少了 assert 数量），仍只构成**一个**候选，候选记录的 `signals` 字段携带命中的全部信号类型（用于错误提示与如实展示），但**信号类型不参与候选去重键，也不参与后续申报覆盖匹配**——候选唯一键与申报匹配键是同一个 `(path, qualified_test_id)`。

1. **信号 1（fix round 1 订正判据，见 finding F4，不再使用"净减少"描述）**：对每个既有测试文件，取 `<base>:<path>` 与 `<commit>:<path>` 两个 commit tree 快照（均经 `git show`，定义见上「快照来源」段）各自的顶层 `def test_*`/`class Test*::def test_*` 的 `qualified_test_id` **集合**（`ast.parse` 语法树遍历）。判据是**集合差集**：旧集合中存在、新集合中不存在的 `qualified_test_id` 即为候选，与本轮是否同时新增了其它测试无关——**新增测试 MUST NOT 抵消已删除测试产生的候选**（例：本轮删除 `test_a`、新增 `test_b`，函数总数不变，`test_a` 仍必须被列为候选）。文件在新版本中整体消失（被删除）视为其全部 `qualified_test_id` 计入候选。
2. **新增 skip/xfail（fix round 3 明确精确边界，不留实现裁量，见 finding F3；fix round 5 收窄别名承诺，见 finding F3）**：范围与匹配规则如下，是本机制唯一的判据口径：
   - **计入范围**：作用于既有测试函数/方法的**装饰器**（`ast.FunctionDef`/`ast.AsyncFunctionDef.decorator_list`）形态的跳过类标记；判定 **MUST NOT 做 import 绑定解析**，只按装饰器表达式在源码中的字面属性访问链（dotted attribute chain 的字面文本）与下列固定拼写逐字匹配（不区分调用是否带参数）：`pytest.mark.skip`、`pytest.mark.skipif`、`pytest.mark.xfail`、`unittest.skip`、`unittest.skipIf`、`unittest.skipUnless`、`unittest.expectedFailure`；以及省略 `pytest.` 前缀、仅以 `mark.` 开头的等价写法（`mark.skip`/`mark.skipif`/`mark.xfail`，对应 `from pytest import mark` 后不改名直接使用的常见风格——这仍是字面拼写匹配，不是符号解析）。以及**新增的模块级或 class 级 `pytestmark`** 赋值（`pytestmark = pytest.mark.skip(...)` 或列表形式 `pytestmark = [pytest.mark.skip(...), ...]`，同样按上述固定拼写清单逐字匹配右侧表达式）——该赋值语句在基线快照中不存在或不含跳过类 marker、当前快照中新增时，视为其作用范围内（模块级则全模块、class 级则该 class 内）**全部**既有测试函数新增了对应的跳过类装饰器，按本信号产生候选。
   - **不计入范围（已知覆盖缺口，MUST 与「覆盖率的如实声明」一节的"确定性覆盖 1/3"并列声明，MUST NOT 假装其不存在）**：
     1. 函数体内的**运行时调用**，如 `pytest.skip("reason")`、`self.skipTest("reason")`、`pytest.xfail("reason")`——这类调用可能被包在 `if`/条件分支里，是否真的会跳过依赖运行时控制流，静态 `ast.parse` 遍历无法确定性判断，本机制 MUST NOT 尝试识别此类形式。
     2. **模块/符号别名（fix round 5 新增，见 finding F3）**：判定不解析 import 绑定，因此 `import pytest as pt` 之后的 `@pt.mark.skip`、`from pytest import mark as m` 之后的 `@m.skip`、`from unittest import skip as s` 之后的裸名装饰器 `@s(...)` 等任何字面拼写不落在上述固定清单内的等价写法，均 MUST NOT 被识别为命中——即使其运行时语义与目标标记完全等价，这是本判据"不解析 import 绑定、只比对字面拼写"这一实现选择的直接代价，MUST NOT 声称"支持所有别名形式"。
     3. **同名但来源无关的装饰器误判风险（fix round 5 新增，见 finding F3，与上一条方向相反的已知代价）**：若某与 pytest/unittest 无关的自定义模块恰好定义了字面拼写相同的属性链（如自定义 `mark.skip`），静态判定无法区分其与官方标记，可能被误判为命中——这与「误报处理的口径」一节"总是有出口、出口成本低"的结论一致：误判成本是一次低成本申报，不是不可申诉的拒绝。
     以上两类别名相关缺口与函数体内运行时调用缺口，属同一批"静态判定的固有边界"，继续完全依赖 review 语义评审兜底，与断言语义放宽、期望值改写并列声明，不得挑一部分声明覆盖而回避另一部分。
   - 判据：对新旧两版仍存在的同一 `qualified_test_id`，比较其（含模块/class 级 `pytestmark` 展开后的）有效跳过类装饰器集合，旧版本不含上述任一"计入范围"形态、新版本新增了至少一个，即为候选。
3. **assert 净减少**：对新旧两版仍存在的同一 `qualified_test_id`，各自统计该函数体内 assert 语句数量，新版本严格少于旧版本即为候选（这是真正的数量判据，与信号 1 的集合差集判据不同，本次订正不影响此信号）。**遍历边界（fix round 2 新增，见 finding F2，明确写死不留实现裁量）**：只计入该测试函数体内**直接**出现的 `Assert` 节点，含该函数体内 `if`/`for`/`while`/`with`/`try`/`except`/`else`/`elif` 等控制流块内部的 assert（这些块与函数体属于同一个函数的执行路径，语法上仍是该函数 `ast.FunctionDef`/`ast.AsyncFunctionDef` 子树的一部分）；**不**递归进入该函数体内**嵌套定义的** `def`/`async def`/`lambda`（即另一个独立的 `ast.FunctionDef`/`ast.AsyncFunctionDef`/`ast.Lambda` 节点）内部的 assert，也不追踪该函数体内调用的其它顶层辅助函数/方法内部的 assert（跨函数调用关系不做静态展开）。实现上等价于：以该测试函数的 `ast.FunctionDef`/`ast.AsyncFunctionDef` 节点为根做一次遍历，遇到子节点是另一个 `FunctionDef`/`AsyncFunctionDef`/`Lambda` 时剪枝（不下探其内部），其余子树正常遍历并统计 `ast.Assert` 节点数。

**整文件删除/重命名的快照缺失规则（fix round 3 新增，见 finding F2）**：信号 1 的集合差集判据在"文件层级"也成立——若某既有测试文件的路径在 `<base>` 端可读取到内容、在 `<commit>` 端读取不到（`git show <commit>:<path>` 返回"路径不存在"这一确定性状态，不是 I/O 层面的对象读取异常），该文件视为整体被删除，其在 `<base>:<path>` 快照中解析出的**全部** `qualified_test_id` 计入候选——这是集合差集判据在"文件消失导致其全部测试标识随之消失"这一场景下的自然推论，不是新规则，只是把已隐含的结论显式写出。这种"新端预期缺失"MUST NOT 被当作上方「判定失败」情形 3 的"快照读取失败"处理。文件**重命名 MUST NOT 被特殊识别或单独处理**：本机制不读取、不依赖 git 的 rename 相似度检测（如 `git diff -M` 产生的 rename 元数据）——上方「变更文件名单枚举协议」的 `--no-renames` 已在命令层面确定性地保证这一点不受调用方仓库 `diff.renames` 等配置影响，一次重命名在本机制眼中就是两个独立事实的组合——旧路径消失（按本段"整文件删除"规则，旧路径下基线全部 `qualified_test_id` 计入候选）+ 新路径新增（按既有"新增测试文件不产生候选"规则，新路径是本轮新增文件，不产生候选）。这意味着一次纯重命名（未改动任何测试内容）会在旧路径产生候选，coder 仍需对每个候选按既有机制逐条申报（例如 `reason` 填"已重命名至 `<新路径>`"、`replacement_coverage` 填"由 `<新路径>::<qualified_id>` 覆盖同名测试"即可通过，不需要新的批量/文件级申报格式，coder 按既有单条声明机制申报一次即可满足其中一个候选的覆盖核验）——这是刻意选择：不对"是否为重命名"做语义推断，避免引入新的误报/漏报来源；单条候选的申报成本本就低（见「误报处理的口径」段），重命名场景下多几条候选不改变该结论。

**语法解析失败属于「判定失败（analysis-failed）」，MUST fail-closed，MUST NOT 使用正则兜底（fix round 3 重新定性，见 finding F1——round 1 曾要求"MUST fail-closed"、同段又写"降级为 unverifiable 放行"两种相反行为，本轮消解为：语法解析失败不属于「基线缺失」而是「判定失败」，与上方「commit 区间不可读取时的门禁行为」一节情形 4 是同一条规则；此处只重申提取阶段的约束，不重复定义判定后果）**：三类信号的函数/装饰器/assert 提取全部依赖 `ast.parse` 语法树遍历；扫描范围内任一既有测试文件，若基线快照（`<base>:<path>`）或当前快照（`<commit>:<path>`）任一侧的源码 `ast.parse` 失败（语法错误），检出算法对该文件只产生一个 `parse_error` 标记，不产生候选、也不进行任何后续信号计算，也 MUST NOT 尝试用正则或其它启发式在解析失败后继续提取候选。该标记向上传递给装订层，按「判定失败」类别统一处理：`record_implement`/`record_fix` MUST fail-closed 拒绝装订，MUST NOT 把该文件的解析失败当作"该文件不产生候选"处理（即 MUST NOT 与「基线缺失」的降级放行语义混用）。这与既有 `_diff_touches_tests` 的"缺数据不误报"原则不冲突——`_diff_touches_tests` 处理的是"没有数据可判"，本情形处理的是"有数据、但判不出确定结果"，二者性质不同，取的行为也刻意相反（详见上文两术语的区分）。

候选集合是三类信号命中项按 `(文件路径, qualified_test_id)` 聚合后的并集。

## `test_tampering_ack` 申报字段（fix round 1 重新设计，见 finding F1/F2/F3）

**上一轮的内联 `path:func:reason` 格式已被判定为结构性缺陷（见「D-2 格式与匹配键订正」）：只有一个自由文本槽位，无法无歧义区分「为何不再适用」与「替代覆盖是什么」两项独立语义；且 RESULT 行本身的 tokenizer（`_parse_result_line`，按 `\s+(?=[a-zA-Z_]+=)` 切词）对值内容里偶然出现的 `词=` 片段没有转义机制，把任意教练文本塞进单行 value 天然脆弱。本 change 改用本仓库已有先例的「RESULT 字段携带一个 kapi 预先算好的确定性路径，实际内容落在该路径指向的文件里」模式——与 `summary=<summary.md 绝对路径>`（本 change 自身、spec-writer 全部 phase 均如此）完全同构，不是新发明一种机制。**

**路径预计算**：`templates.py` 渲染 implement/fix 的 coder prompt 时，与计算 `summary_path = f"{base}/implement.summary.md"`（`base = _paths.base_for(p, seq, change_id)`）同一处逻辑，一并计算：

- `implement`：`ack_path = f"{base}/test-tampering-ack.json"`
- `fix-rN`：`ack_path = f"{base}/round-{round_n}.test-tampering-ack.json"`

该路径作为新增 Runtime Variable（如 `ACK_PATH`）写入 prompt 文件，与 `SUMMARY_PATH` 同一处出现。coder MUST NOT 自行决定路径。

**RESULT 字段语义**：`test_tampering_ack=<ack_path>`。候选集合为空时该字段不出现在 RESULT 行也不报错（真正的"条件必填"，`RESULT_REQUIRED_KEYS` 固定 `frozenset` 机制不变，理由同上一轮 D-2：不塞进无条件必需键集合）。候选集合非空时：

1. 字段缺失 → 视为「候选集合全部未覆盖」，走拒绝装订路径；
2. 字段值与 kapi 预计算的 `ack_path` 不一致，或该路径文件不存在/不是合法 JSON → 同样视为「候选集合全部未覆盖」（不信任 coder 自报的任意路径，只认 kapi 预先给定的那一个）；
3. 文件存在且是合法 JSON 时，kapi 读取并校验其内容。

**JSON 文件格式**：顶层为一个数组，每个元素是一条候选声明，恰好含四个字符串字段：

```json
[
  {
    "path": "tests/test_foo.py",
    "qualified_id": "TestFoo::test_bar",
    "reason": "该测试覆盖的旧行为已被移除，见 proposal.md 「What Changes」第 2 条",
    "replacement_coverage": "由 tests/test_foo.py::TestFoo::test_bar_v2 覆盖等价场景"
  }
]
```

- `path` + `qualified_id` 即候选唯一键（与检出算法的候选聚合键**是同一个键**，不含 signal——直接解决 F3 的匹配键不一致问题）。
- `reason`（为何不再适用）与 `replacement_coverage`（替代覆盖是什么）必须均为非空字符串；kapi 只校验非空，MUST NOT 校验内容是否语义成立。
- 任意自由文本内容（含冒号、竖线、等号、换行）均由 JSON 原生转义安全承载，不存在此前内联格式的歧义问题。

**覆盖核验**：kapi 对候选集合中的每个 `(path, qualified_id)`，检查 JSON 数组中是否存在同键、且 `reason`/`replacement_coverage` 均非空的条目；缺失或对应条目三要素不全，该候选计入"未覆盖"列表。

检出与申报核验作为 `_missing_required_keys` 之外的独立一步，在 commit 存在性/祖先链核验通过之后、`_do_phase_exit(status="done")` 之前执行；存在未覆盖候选时，走与 `rerun-tests-failed` 同构的失败路径：`_do_phase_exit(status="failed", extra={"reason": "test-tampering-undeclared", "candidates": [...]})`，返回体的 `candidates` 列出每个未覆盖候选的 `{"path", "qualified_id", "signals": [...]}`。

## 候选申报接入 review 输入（fix round 4 新增，见 finding F1；fix round 6 补充持久化文件 schema 与可观察后置条件，见 finding F1/F2；fix round 7 按编排者裁决收窄两处无法兑现的保证，见 finding F1/F2）

**问题**：上一轮的 spec/design/tasks 全程声明"kapi 不对申报内容做语义裁决，语义合理性留给 review"，但从未有任何一处规定 review 能看到、或必须评审这些申报内容——`test_tampering_ack` 指向的 JSON 文件只被 kapi 用于覆盖率核验（是否逐项覆盖候选），核验通过后即被"抛弃"，从不进入 reviewer 的输入。这意味着 coder 只要把 `reason`/`replacement_coverage` 填成任意非空文本（例如"这个测试不再需要"/"已被移除"）就能通过硬门，而 reviewer 根本看不到这段文本、也无从对它作出判断——声明中的"分工"只落地了一半。

**修复方案：复用既有 `focus.py` 阶段产出持久化 → focus 渲染注入机制，不新造并行通道**：

1. **持久化候选申报 + 调用返回后的可观察后置条件，不依赖"同一事务"「任何时刻不可观察中间态」这类无法兑现的措辞（fix round 5 扩展 + fix round 6 收窄承诺 + fix round 7 进一步收窄为返回后后置条件并补偿失败路径，见 finding F2）**：`record_implement`/`record_fix` 成功装订（候选集合非空且完整申报，或候选集合为空无需申报）时，若本轮确有候选（即触发过硬门），在装订成功分支追加一步：把规范化候选（`path`/`qualified_id`/`signals`）与对应申报（`reason`/`replacement_coverage`，来自已校验通过的 ack JSON）合并，写入一份新的 JSON 文件——落点与命名和 `test_tampering_ack` 的 `ACK_PATH` 同构：
   - `implement`：`<base>/test-tampering-candidates.json`
   - `fix-rN`：`<base>/round-{N}.test-tampering-candidates.json`

   同时在该 phase 的持久化状态中写入 `phases[<phase-name>]["test_tampering_candidates_written"] = true` 与 `phases[<phase-name>]["test_tampering_candidates_count"] = <数组元素个数>`（`<phase-name>` 为 `"implement"` 或 `"fix-r{N}"`）——这是本轮新增的持久化字段，与「检出基线」一节的 `phase_enter_head` 并列。

   **文件写入与状态字段写入是两次独立 I/O，不假装它们能被一个跨文件的底层原语"同一事务"完成，也不承诺"调用执行过程中任意时刻均不可观察中间态"（fix round 7 收窄，见 finding F2）**；实现可以自行选择先后顺序。本契约收窄为**调用返回后的可观察后置条件**，MUST 恰好落入以下三个互斥结果之一（**fix round 8 明确三态、消解与"不遗留部分状态"的矛盾，见 finding F1**）：

   1. **一致写入（`status="done"`）**：两步都成功，文件与标记均存在且一致。
   2. **补偿成功（`status="failed"`）**：先写文件后写标记、标记失败时，MUST 尝试在返回失败前删除/失效已写入的候选文件；先写标记后写文件、文件写入失败时，MUST 尝试在返回失败前撤销已写入的标记字段；补偿成功后装订整体失败（不进入 review/archive）。**MUST 只对情形 1、2 承诺"不遗留任何一步的部分持久化产物、不遗留可被后续 focus 渲染误读为‘本轮无候选’或‘已覆盖’的持久化状态"**——这是上一轮版本的表述唯一站得住脚的适用范围。
   3. **补偿失败（`status="failed-dirty"`）**：补偿操作本身也失败（例如删除文件时再次发生 I/O 错误）。命中时 MUST NOT 以 `status="done"` 结束；装订仍判定为失败，但**状态值 MUST 与情形 2 明确区分**——独立字面值 `status="failed-dirty"`，MUST NOT 与情形 2 共用 `status="failed"`；错误载荷 MUST 携带一个独立错误码（如 `test-tampering-persist-compensation-failed`，与 `test-tampering-undeclared`/`test-tampering-range-unreadable` 均不同），并标注遗留产物的具体位置（候选文件路径、涉及的标记字段名），供编排者人工核查。**本情形是唯一被明确允许遗留部分持久化产物的结果**——上一轮版本把"不遗留部分状态"写成对所有失败路径的无条件承诺，与本情形的存在直接矛盾；本轮订正为只对情形 1、2 承诺该性质。**后续重试**：该 phase 因 `failed-dirty` 判失败后若重派/重交，重新执行候选申报持久化 MUST 整体覆盖写入两步内容，不得假设遗留产物仍可信、可复用，覆盖成功后按情形 1/2 判定。**人工恢复路径**：`failed-dirty` MUST NOT 被静默略过或自动清理，本 change 不新增自动化清理机制处理它——错误载荷如实上报遗留产物位置即完成本能力的责任边界，是否/如何人工修复留给编排者判断。

   这不要求底层文件系统提供跨文件事务能力，也不要求两次 I/O 之间的窗口期对并发读者不可观察——只要求 kapi 在检测到第二步（或补偿步骤）失败时如实判失败、按上述三态如实归类、不掩盖遗留产物，这是可测试、可故障注入验证的行为，不是对"原子性"或"任意时刻不可观察"的空洞承诺。候选集合为空的轮次：不产生候选申报 JSON 文件（与 `fixed-history.json` 对无内容轮次不写入的先例一致），也 **MUST NOT** 设置 `test_tampering_candidates_written`/`test_tampering_candidates_count`（标记缺失是"该轮候选集合为空、硬门未触发"这一状态的唯一合法表示，与「标记为 true 但文件缺失/损坏」在下一步中被严格区分处理）。这一步复用 `focus.py::write_fixed_history_json` 的同构写法（同一模块内新增一个姊妹函数，MUST NOT 引入新的持久化机制或存储位置约定）。

   **持久化文件 schema（fix round 7 收窄，见 finding F1——删除「键集合与预期集合一致」保证）**：数组，每个元素恰好含 `path`（非空 string）、`qualified_id`（非空 string）、`signals`（非空 string 数组）、`reason`（非空 string）、`replacement_coverage`（非空 string）五个必填字段；数组长度 MUST 等于同时写入的 `test_tampering_candidates_count`。**不再要求**「元素 `(path, qualified_id)` 键集合 MUST 与本轮实际完整覆盖的候选键集合逐一相等」——focus 阶段没有独立于该文件之外的预期候选键集合可供比对（该文件本身就是候选键集合的唯一持久化来源），这条保证无法被兑现，也 MUST NOT 通过新增「独立持久化候选键摘要」或「按已落盘 commit 重算」等机制补上（那是又一层新脚手架）。校验止于 schema 合法性（字段/类型/必填/非空）与数量一致性（数组长度 == count）两项；等数量的键替换（如 A 被误写成不在候选集合中的 B，数组长度仍与 count 相符）是本能力如实承认的已知覆盖缺口，继续依赖 review 语义评审兜底。

2. **focus 渲染读取注入，依据持久化标记区分"合法缺失"与"预期存在却读不到/读到的不完整"（fix round 5 重新设计 + fix round 6 补充 schema 校验，见 finding F1/F2）**：`focus.py` 新增 `extract_test_tampering_declarations(base, round_n, phase_flags)`（`extract_fixed_history` 的同构姊妹函数，额外接收 `phase_flags`——round 0 传入 `entry["phases"].get("implement", {})`，round N 传入 `{"implement": entry["phases"].get("implement", {}), "fix-r1": entry["phases"].get("fix-r1", {}), ..., "fix-r{N}": entry["phases"].get("fix-r{N}", {})}`，其中 `entry` 即 `render()` 已在读取 `fixed_history` 时取得的同一 run 状态条目，不新增状态读取通道）：对本轮可见范围内的每个 phase，先读取该 phase 的 `test_tampering_candidates_written` 标记，再决定如何处理对应文件：
   - **标记不存在或为 false**：该轮候选集合为空、硬门未触发，对应候选申报文件预期本就不存在——MUST 跳过，不读取、不报错，这是合法的正常状态（与「已知覆盖缺口」的候选集合为空场景是同一件事的两个观察角度）。
   - **标记为 true**：该轮曾触发硬门并成功装订，对应候选申报文件预期存在且须满足上方 schema——MUST 尝试读取并校验。以下任一情形均视为"预期存在的历史证据丢失或不完整"（不是"该轮本就无候选"）：文件不存在；文件内容不是合法 JSON；内容是合法 JSON 但不是数组，或元素缺必填字段/字段为空，或数组长度与 `test_tampering_candidates_count` 不一致。命中以上任一情形 MUST NOT 静默跳过、MUST NOT 当作空列表或部分列表处理（**fix round 7 删除，见 finding F1**：不再校验 `(path, qualified_id)` 键集合与"预期候选键集合"是否一致——该预期集合并无独立于本文件之外的来源，这条校验无法兑现，详见上方 schema 段说明）：`extract_test_tampering_declarations` MUST 抛出一个可被 `render()` 捕获并转为结构化失败的异常（例如复用/新增一个专用异常类型），`render()` 捕获后 MUST 通过既有 `_io.emit_error(...)` 路径中止渲染并返回非零退出（与 `render()` 内 `missing_implement_commit`/`project_context_missing` 两处既有错误路径同构，错误 reason 建议为 `test-tampering-history-missing`）——focus 渲染 MUST NOT 在缺失或损坏这部分内容的情况下继续拼出一份看似完整的 focus 文本交给 reviewer，也 MUST NOT 因为 JSON 语法本身合法就放松 schema/一致性校验。
   非空且校验通过时新增 `render_test_tampering_section(items)`（`render_fixed_history_section` 的同构姊妹函数）：渲染出一个独立 markdown 段落，逐条列出 `path`/`qualified_id`/`signals`/`reason`/`replacement_coverage`；空列表返回 `""`。`render()` 在拼接 `history_block` 的同一处逻辑追加拼接这一新段落（round 0 与 round N 模板均适用），不引入并行的渲染路径或第二套 focus 组装流程。
   **命名边界**：本步的"预期存在却读不到/读到的不完整"（`test-tampering-history-missing`）是 focus 渲染/review 准备阶段的失败，与「commit 区间不可读取时的门禁行为」一节的「基线缺失（baseline-absent）」/「判定失败（analysis-failed）」是两套不同阶段（前者发生在 `record_implement`/`record_fix` 装订前的检出阶段，后者发生在装订成功之后的 focus 渲染阶段）、不同触发条件的失败态，MUST NOT 复用后两者的术语或降级放行语义，也 MUST NOT 被合并成同一条判定路径描述。
3. **reviewer 判据复用同一常量，不新建平行判据；候选申报只进入 reviewer 输入供其审查，系统不保证逐项裁决（fix round 5 收窄承诺，见 finding F4）**：`_output_requirements_block()` 的输出要求文案追加一行，明确指示 reviewer——若 focus 文本含候选申报段落，reviewer 可依据既有 `STUB_AND_TEST_TAMPERING_BLOCKING` 常量对其中的声明作出判断，判定某条声明不成立时可产生 blocking finding。实现上通过 f-string 直接插值 `STUB_AND_TEST_TAMPERING_BLOCKING` 常量本体（与既有 `_output_requirements_block()` 内"反 stub / 反删测判据：{STUB_AND_TEST_TAMPERING_BLOCKING}" 那一行是同一处引用同一常量），MUST NOT 另写一份文案相近但不逐字相同的判据说明——避免两处判据文案漂移。**这一步兑现的边界仅止于"候选申报内容确定性地出现在 reviewer 的输入文本里、且指示 reviewer 可以评估它"**；reviewer 是 LLM，其输出是一份 findings 列表，没有任何确定性手段能核验它是否逐条审查了每一条候选申报——kapi MUST NOT 声称、也不得在 spec/design/proposal 的任何表述中暗示"reviewer MUST 对每条候选申报作出裁决"这类可被读成能兑现的保证；准确表述是"申报内容进入 reviewer 输入供其审查，reviewer 可以对其产生 blocking finding，但系统不保证逐项覆盖"。本 change MUST NOT 为弥补这一点新增任何"解析 reviewer 输出、与候选集合逐项比对"的核对机制（那正是 `category_recurrence` 式的启发式核对，本 change 开篇已裁决过不走这条路，见「与 category_recurrence 的对照」一节）。

**范围边界（本轮刻意不做的事）**：只做"候选申报进入 review 输入 + reviewer 可评估"这一条接线；MUST NOT 扩张硬门本身的检出范围（三类语法信号不变）；MUST NOT 新增 `kapi verify` 子命令；MUST NOT 改动 `spec_report.py` 既有 warn 语义；MUST NOT 触碰 `max_rounds` / `verify-tests-rerun` 笼子 / telemetry cages / 自治理线机制；MUST NOT 引入除本节所述持久化文件、持久化标记与 focus 渲染拼接之外的任何新机制；MUST NOT 新增任何"核对 reviewer 是否逐项裁决"的机制。

## Risks / Trade-offs

- **误报**（如测试函数跨文件移动）：见「误报处理的口径」段——代价是一次低成本申报，不是阻塞，可接受。
- **语言范围局限于 Python/pytest**：本仓库测试栈目前就是 pytest，v1 不引入多语言检出框架；若未来需要覆盖其它语言测试，需要独立 change 扩展信号提取器，不在本 change 范围内。
- **`implement` 新增的 `phase_enter_head` 字段与 `record_implement`/`record_fix` 新增的 `test_tampering_candidates_written`/`test_tampering_candidates_count` 两个字段**是本 change 对既有持久化结构的扩展点（fix round 5 更新计数，见 finding F2——此前误述为"唯一扩展点"；fix round 6 新增 `test_tampering_candidates_count` 用于 schema 一致性校验，见 finding F1），均需在 `tests/test_pipeline.py` 中显式覆盖各自的写入/读取路径，避免它们和 `change-wall-clock-budget` 新增的 `prior_attempts_duration_ms`/`attempt` 字段在 `_do_phase_enter`/`record_implement`/`record_fix` 的同一段 `mutate()` 逻辑里产生遗漏或冲突；同时需覆盖「reentry 不覆盖非空基线」路径（见「检出基线」一节 fix round 1 新增段落），确保该行为与既有 `attempt` 递增逻辑共存不冲突；还需覆盖「文件写入与标记写入任一失败时另一步被撤销」的故障注入路径（见 finding F2），确保二者共存时不产生"文件存在标记缺失"或"标记为真文件缺失"的部分写入残留。
- **`test_tampering_ack` 的 JSON 声明文件路径不匹配**：coder 若未按 `ACK_PATH` Runtime Variable 写入文件（如写到了别处、或干脆没写），kapi 按设计将其等价于"候选全部未覆盖"处理——这是刻意的保守选择（宁可误拒要求补交，不信任 coder 自报路径），需在 coder 契约文案（任务 5）中把 `ACK_PATH` 的强制性讲清楚，避免误拒概率升高。
- **候选申报段落使 focus 文本变长**：候选数量多、跨轮累积时段落会变长，但这是必要成本——省略这段内容等价于让 reviewer 在完全看不到申报文本的情况下被要求"信任硬门已经把关"，与本 change 的分工声明直接矛盾；且候选集合为空的绝大多数轮次不产生该文件，段落不出现，不构成常态负担（同「误报处理的口径」段"平时不打扰、异常才拦"的设计取向）。
- **本机制确定性保证的边界止于"申报存在且三要素齐全"，不延伸到"申报理由是否成立"（fix round 5 显式记录，见 finding F4——编排者裁决：这是本设计的天花板，不是可修的缺陷）**：`record_implement`/`record_fix` 的硬门只能确定性核验候选是否被逐项申报、申报的三要素字段是否非空；候选申报是否真的进入了 reviewer 的输入文本，本 change 通过 focus 渲染注入这一步确定性地保证（可测试、可断言）；但"申报理由/替代覆盖是否语义成立"、"reviewer 是否真的逐条审查了每条申报"，二者都属于 LLM 语义判断的范畴，没有任何确定性手段能验证 reviewer 输出是否覆盖了每一条候选——这不是可以靠新增机制堵上的漏洞，而是"kapi 只查完整性、review 裁决合理性"这一分工模型本身的天花板。MUST NOT 通过解析 reviewer 输出并与候选集合做逐项核对来"证明"覆盖率（那正是本 change 开篇引以为戒的 `category_recurrence` 式启发式核对，见「与 category_recurrence 的对照」一节），MUST NOT 在任何文档表述中把这一边界写成能兑现的承诺。
