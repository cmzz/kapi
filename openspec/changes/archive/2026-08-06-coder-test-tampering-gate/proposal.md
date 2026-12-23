## Why

`test-coverage` 是跨 378 run 的第二高 blocking 类别（162 次）；仅 2026-08-05 的 change-wall-clock-budget 一条 change 内就出现 3 次测试篡改事件（r0 两次、r3 一次），且编排者每一轮 fix 指令都明写了"MUST NOT 弱化断言/删除测试"，仍然发生。既有 `coder-no-stub-guardrails` 的两条 Requirement 全部落在 prompt 层（coder 契约 Guardrails 文案 + `src/kapi/focus.py::STUB_AND_TEST_TAMPERING_BLOCKING` 的 reviewer 判据文案），没有一行代码读 diff 判定——这是不变量 1「生成 ⊥ 验证」在测试层的直接违反：coder 弱化测试等于自己修改了验证装置本身，而验证装置的完整性恰恰不该由被验证方单方面自证。

同一批 telemetry 里，本仓库已有一个结构同类物 `category_recurrence_after_sweep_claim`（同样是"diff 对 coder 自报的核对"），14 天触发 856 次、误报率高，已于 2026-08-05 由 change-wall-clock-budget 拆除。它失败的根因是**判定信号本身不可靠**（"某类别是否已被清扫"没有确定性判据，只能靠 LLM 自报再由启发式核对语义）。本 change 因此把范围收紧到**语法层面确定可判、误报接近零**的三类信号，宁可覆盖不全，也不要制造第二个噪音源。

## What Changes

- 新增 **测试篡改确定性检出**：在 `record_implement` / `record_fix`（`src/kapi/pipeline.py`）装订前，对本轮 phase 自身的 commit 区间（`implement`：phase-enter 时捕获的 `git rev-parse HEAD` → 本轮 commit，且该基线 MUST 只在 phase 首次进入时捕获、同一 phase 内重入（含因本硬门拒绝装订后的重交）MUST NOT 覆盖已存在的基线，详见 design.md「检出基线」；`fix-rN`：上一 phase 已成功装订的 commit → 本轮 commit，复用 `spec_report.py::_verify_regressions` 已有的 `prev_commit` 链式取法）做三类语法层扫描：
  1. 基线快照中存在、当前快照中消失的测试标识（`qualified_test_id`，格式 `ClassName::method` 或裸 `function`，用以消歧同名方法跨类重复的情形）——判据是**集合差集**，本轮新增的其它测试 MUST NOT 抵消已删除测试产生的候选（删一个、增一个，删除的那个仍是候选）；测试文件被整体删除或重命名（旧路径消失）时，基线中该文件全部标识按同一判据计入候选，重命名 MUST NOT 被特殊识别（按"旧路径删除 + 新路径新增"两个独立事实处理，详见 design.md「检出算法」）——变更文件名单的取得固定使用 `git diff --no-renames --name-status -z <base>..<commit>`，显式禁用 rename detection，不受调用方仓库 `diff.renames` 等 git 配置影响（fix round 8 新增，见 finding F2，详见 design.md「变更文件名单枚举协议」）；
  2. 新增 skip / xfail 标记（作用于既有测试）——精确边界为装饰器形态（含 `skipif`/`xfail`/`unittest.skip*`/`expectedFailure` 及模块/class 级 `pytestmark`），按字面拼写匹配、不解析 import 绑定；函数体内运行时调用（如 `pytest.skip(...)`）与 `import ... as` 等别名导入形式均不计入范围，属已知覆盖缺口（详见 design.md「检出算法」）；
  3. 仍存在的既有测试函数体内，`assert` 语句净减少（这一项才是真正的数量判据）。
  三类信号命中项按 `(测试文件路径, qualified_test_id)` 聚合为候选，不含信号类型——同一测试同时命中多类信号仍只构成一个候选，只需一条申报覆盖。
  测试文件范围判定为**唯一口径**：路径命中 `spec_report.py::_TEST_PATH_RE`（既有启发式，只读复用）**且**扩展名为 `.py`；v1 目标语言为 Python/pytest 栈，不使用 `tests/test_*.py` 这类容易被误读为字面 glob 的表述（精确谓词见 design.md「检出算法」）。
- 新增 RESULT 结构化申报字段 `test_tampering_ack`：值为 kapi 预先计算并通过 Runtime Variable（`ACK_PATH`）告知 coder 的一个 JSON 声明文件绝对路径（与既有 `summary=<路径>` 同构，不是内联 `key:value` 文本）。**条件必填**——仅当上述扫描的候选集合非空时才要求 coder 提供该字段并写入该文件；候选集合为空时不要求。JSON 文件内每条候选声明含四个字段：`path`、`qualified_id`（与候选唯一键同构）、`reason`（为何不再适用）、`replacement_coverage`（替代覆盖是什么），kapi 只校验后两者**存在**（非空字符串），不校验其内容是否成立（语义判断留给 review）。候选集合非空但字段缺失、文件路径不匹配/不可读、或候选未被逐项覆盖 → 装订以结构化错误拒绝，错误载荷列出未覆盖的具体候选项（文件 + `qualified_test_id`），供 coder 补齐重交。
- **明确排除**断言语义放宽识别（`==`→`in`/`>=`、`assertEqual`→`assertIn` 等）与"改写期望值以接受当前行为"识别：前者语法可见但误报率高（合法重构常改断言形态），后者根本无语法信号。这两类继续由 review 语义评审兜底（2026-08-05 的三次真实事件中，review 三次全部抓到）。
- **如实声明覆盖率**：以 2026-08-05 的三次真实事件校准，本硬门只能确定性覆盖其中第二次（批量删测并替换为"函数不存在"断言）；第一次（trigger 集合断言由 `==` 弱化为子集判断）与第三次（终末超时回归测试被改写为接受丢时长和无观测）仍只能靠 review 语义评审。design.md 与 spec.md 均如实写明这一 1/3 覆盖边界，不宣称硬门覆盖全部测试篡改。
- **候选申报接入 review 输入**（fix round 4 新增，见 design.md「候选申报接入 review 输入」；fix round 5 补齐持久化标记与承诺边界，见 finding F2/F4；fix round 6 补齐 schema 一致性校验与可观察后置条件，见 finding F1/F2；fix round 7 收窄两处无法兑现的保证，见 finding F1/F2）：装订成功且本轮确有候选时，规范化候选（`path`/`qualified_id`/`signals`）与对应申报（`reason`/`replacement_coverage`）被持久化为 JSON 文件（须满足固定 schema：数组，每元素恰含五个非空必填字段，数组长度等于同时写入的 `test_tampering_candidates_count`；**不再要求元素的 `(path, qualified_id)` 键集合与"预期候选集合"逐一相等**——focus 阶段没有独立于该文件之外的预期候选键集合可供比对，这条保证无法兑现，已删除，等数量的键替换是本能力如实承认的已知覆盖缺口，继续由 review 兜底），同一分支内写入该 phase 的 `test_tampering_candidates_written` 标记与 `test_tampering_candidates_count` 计数字段；文件写入与标记/计数写入是两次独立 I/O，MUST NOT 用"同一事务"「任何时刻不可观察中间态」这类不可兑现的措辞描述二者关系，契约收窄为**调用返回后的可观察后置条件**，MUST 恰好落入三个互斥结果之一（fix round 8 明确三态，见 finding F1）：① 两步都成功（`status="done"`）；② 第二步失败但补偿撤销第一步产物成功（`status="failed"`，此时**才**承诺不遗留"文件存在标记缺失"或"标记为真文件缺失"的持久化状态）；③ 补偿操作本身也失败（`status="failed-dirty"`，与②明确区分为独立状态值，携带独立错误码 `test-tampering-persist-compensation-failed`，**明确允许**遗留未清理的部分产物，错误载荷标注遗留位置供人工核查；后续重派/重交时须整体覆盖写入，不信任遗留产物；本 change 不新增自动化清理机制处理该遗留状态）。候选集合为空的轮次三者皆不写入，标记缺失/false 是"该轮无候选"的唯一合法表示。`focus.py::render` 渲染 review focus 文本时依据该标记决定行为：标记不存在/false → 跳过（合法缺失）；标记为 true 但文件缺失、不是合法 JSON、或虽是合法 JSON 但不满足上述 schema（结构错误、内容为空、数组长度与计数不符）→ MUST fail-closed 中止渲染（区别于"合法缺失"，不静默跳过、不只渲染部分候选）；标记为 true 且文件合法且满足 schema → 读取并注入 focus 文本，使 reviewer 输入中可逐条追溯候选与申报。reviewer 可依据既有 `STUB_AND_TEST_TAMPERING_BLOCKING` 判据（复用同一常量，不新建平行判据）对申报的合理性作出判断，判定不成立可产生 blocking finding——但 kapi MUST NOT 声称能保证 reviewer 已逐项裁决每条申报：这一步兑现的确定性边界止于"候选申报确定性地进入了 reviewer 输入"，不延伸到"reviewer 是否真的评估了每一条"（没有确定性手段可核验这一点，也 MUST NOT 新增此类核验机制）。

## Non-Goals

- **不判断删测是否合理**：kapi 只校验申报三要素是否存在，不做语义裁决（是否合理留给 review）。
- **不引入受保护路径清单 / 治理 ack / 信任根等自治理线机制**：该线已证伪放弃，见 内部研究资料（未公开）。
- **不调整** `max_rounds` / `verify-tests-rerun` 笼子 / telemetry cages 观测偏差。
- **不改动** `coder-no-stub-guardrails` 既有两条 prompt 层 Requirement（本 change 是在其上新增确定性层，不替换、不裁剪）。
- **不识别断言语义放宽**（`==`→`in` 等）或期望值改写——语法层无确定性判据或误报率过高，MUST NOT 纳入硬门（D-1 裁决）。
- **不新增 `kapi verify` 子命令**，不要求 `kapi-run.md` 新增调用点——门直接嵌入既有 `record_implement`/`record_fix`（D-3 裁决）。
- **不改动或取代** `spec_report.py::_verify_regressions` / `_diff_touches_tests` 的既有 warn 语义——二者方向相反（`_verify_regressions` 核对"声称加了测试是否真加了"，本 change 检出"删了测试是否申报了"），互补而非替代（D-5 裁决）。
- **不跨轮累计基线**：检出基线为本轮 phase 自身的 commit 区间，不是整个 change 的原始 HEAD——避免前几轮已申报并经 review 放行的删测在后续每一轮重复触发、制造递增噪音（D-4 裁决，`category_recurrence` 式失败模式的直接前车之鉴）。

## Capabilities

### New Capabilities

- `coder-test-tampering-gate`：三类语法层确定性信号的检出范围与算法边界；`test_tampering_ack` 申报字段的 RESULT 契约（条件必填、三要素、只校验存在性）；装订前拒绝的结构化错误契约；基线口径（本轮 phase 区间）；与既有 `coder-no-stub-guardrails`（prompt 层）、`_verify_regressions`（方向相反的既有确定性核对）的边界关系。

## Impact

- **新增**：测试篡改检出模块（候选落点 `src/kapi/pipeline.py` 内新增私有函数，或独立小模块 `src/kapi/test_tampering.py`，由 write 轮按现有代码组织风格取舍并在 design 中明确）；`RESULT_REQUIRED_KEYS["fix"]`／`RESULT_REQUIRED_KEYS["implement"]` 视候选集合状态条件性要求 `test_tampering_ack`（不是无条件必需键，需要在既有"固定 frozenset 必需键"机制之外新增条件校验分支）；`record_implement`/`record_fix` 各新增一段装订前检查（与 `_should_rerun_tests` 同构的"检查失败即拒绝装订"先例）；`_do_phase_enter` 为 `implement` phase 新增一个基线 HEAD 捕获点，且该捕获 MUST 只在首次进入时写入、同一 phase 重入 MUST NOT 覆盖已存在的非空基线（`fix-rN` 复用既有 `implement_commit`/前一 fix 轮 `commit` 链式取法，该值只在成功装订时写入，天然不受本轮重交影响，不需要新捕获逻辑）；`record_implement`/`record_fix` 成功装订分支新增两个持久化字段 `test_tampering_candidates_written`/`test_tampering_candidates_count`（fix round 5 新增标记、fix round 6 新增计数字段，见 finding F1/F2），与候选申报 JSON 文件的写入是两次独立 I/O、第二步失败须撤销第一步产物并整体判失败（不使用"同一事务"这类不可测的措辞，详见 design.md）；`templates.py` 渲染 implement/fix prompt 时新增 `ACK_PATH` Runtime Variable 的确定性路径预计算（与 `SUMMARY_PATH` 同一处逻辑、同一 `base` 变量）。
- **修改**：coder agent 契约（`plugins/kapi/agents/kapi-coder.md` 或等价渲染源）新增对 `test_tampering_ack` 字段（值为 `ACK_PATH` 指向的 JSON 声明文件）格式与触发条件的说明；`templates.py` 的 implement/fix RESULT 行示例格式同步补充该字段；`src/kapi/focus.py` 新增候选申报的持久化写入（`record_implement`/`record_fix` 成功装订分支调用）、`extract_test_tampering_declarations`/`render_test_tampering_section` 两个同构姊妹函数（前者依据 `test_tampering_candidates_written` 标记区分"合法缺失"与"预期存在却读不到"，后者不变），以及 `render()` 拼接逻辑（含标记为 true 但文件缺失/损坏时的 fail-closed 错误路径）与 `_output_requirements_block()` 输出要求文案的追加（复用 `STUB_AND_TEST_TAMPERING_BLOCKING` 常量本体，不新建判据文案）。
- **不涉及**：`spec_report.py::_verify_regressions`/`_diff_touches_tests` 的既有实现与 warn 语义（只读复用其 `_TEST_PATH_RE` 启发式，不改其函数）；`max_rounds`；`verify-tests-rerun` 笼子；`kapi-run.md`；`coder-no-stub-guardrails` 既有两条 Requirement。
- **测试**：`tests/test_pipeline.py`（新增检出算法单测 + `record_implement`/`record_fix` 装订前拒绝、装订成功后候选申报持久化的集成测试）、必要时新增 `tests/test_test_tampering.py`（若拆出独立模块）、`tests/test_focus.py`（新增候选申报的读取/渲染/注入单测）。
