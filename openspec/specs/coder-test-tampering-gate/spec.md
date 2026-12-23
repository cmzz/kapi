# coder-test-tampering-gate Specification

## Purpose
TBD - created by archiving change coder-test-tampering-gate. Update Purpose after archive.
## Requirements
### Requirement: 三类语法层测试篡改信号的确定性检出

`record_implement` / `record_fix` 在装订前，MUST 对本轮 phase 自身的 commit 区间（`implement`：phase-enter 时捕获的基线 HEAD → 本轮 commit；`fix-rN`：上一 phase 已落盘的 commit → 本轮 commit）扫描既有测试文件，检出以下三类且仅以下三类语法层信号：

1. 基线快照中存在、当前快照中消失的测试标识（`qualified_test_id`：`ClassName::method_name` 或裸 `function_name`）——判据为**集合差集**，MUST NOT 使用函数数量净变化作为判据；本轮新增的其它测试标识 MUST NOT 抵消已消失的测试标识产生的候选。测试文件本身在当前快照中整体消失（被删除，含因重命名导致原路径消失）时，其在基线快照中的**全部** `qualified_test_id` MUST 计入候选——这是集合差集判据在"文件消失"场景下的自然推论；文件重命名 MUST NOT 被特殊识别或单独处理，一律按「旧路径删除（旧路径下基线全部标识计入候选）+ 新路径新增（新路径不产生候选）」两个独立事实处理，不依赖 git 的 rename 相似度检测元数据；
2. 新增 skip / xfail 标记（作用于新旧两版均存在的既有测试函数）。判定 MUST NOT 做 import 绑定解析，只按装饰器表达式在源码中的字面属性访问链（dotted attribute chain 的字面文本）逐字匹配。**计入范围**：字面拼写为 `pytest.mark.skip`、`pytest.mark.skipif`、`pytest.mark.xfail`、`unittest.skip`、`unittest.skipIf`、`unittest.skipUnless`、`unittest.expectedFailure` 之一（不区分调用是否带参数），或省略 `pytest.` 前缀、仅以 `mark.` 开头的等价写法（`mark.skip`/`mark.skipif`/`mark.xfail`，对应 `from pytest import mark` 后不改名直接使用的写法，仍是字面拼写匹配非符号解析），以及新增的模块级/class 级 `pytestmark` 赋值（右侧表达式同样按上述固定拼写清单匹配；命中时视为其作用范围内全部既有测试函数新增了对应装饰器）。**不计入范围（已知覆盖缺口，MUST 与本能力"确定性覆盖 1/3"的如实声明并列写明，MUST NOT 假装不存在）**：(a) 函数体内的运行时调用（如 `pytest.skip(...)`、`self.skipTest(...)`），因其是否真的跳过依赖运行时控制流，静态解析无法确定性判断，MUST NOT 尝试识别；(b) **模块/符号别名**：`import pytest as pt` 之后的 `@pt.mark.skip`、`from pytest import mark as m` 之后的 `@m.skip`、`from unittest import skip as s` 之后的裸名装饰器 `@s(...)` 等任何字面拼写不落在上述固定清单内的等价写法，即使运行时语义等价，MUST NOT 被识别为命中——判定不解析 import 绑定，MUST NOT 声称"支持所有别名形式"；(c) 与上一条方向相反的已知代价：与 pytest/unittest 无关的自定义模块若恰好定义了字面拼写相同的属性链（如自定义 `mark.skip`），可能被误判为命中，静态判定无法区分来源；
3. 新旧两版均存在的既有测试函数体内，`assert` 语句数量净减少（此项为真正的数量判据）。**遍历边界（MUST 明确、不留实现裁量）**：只计入该测试函数体内**直接**出现的 `assert` 语句，包含该函数体内 `if`/`for`/`while`/`with`/`try`/`except`/`else`/`elif` 等控制流块内部的 assert（这些块仍属于该函数自身的执行路径）；MUST NOT 递归进入该函数体内**嵌套定义**的 `def`/`async def`/`lambda`（另一个独立的函数/lambda 节点）内部统计 assert，也 MUST NOT 追踪该函数体内调用的其它顶层辅助函数/方法内部的 assert（不做跨函数静态展开）。

测试文件范围判定：路径命中既有 `_TEST_PATH_RE` 启发式（路径分段含 `test(s)`/`spec(s)`，大小写不敏感）**且**文件扩展名为 `.py`，二者同时满足才落入检测范围；这是本能力唯一的范围判定口径。

**快照来源（MUST 唯一且明确）**：三类信号所比较的"基线快照"与"当前快照"均取自 commit tree——基线快照为 `<base>:<path>`，当前快照为 `<commit>:<path>`（`<base>`/`<commit>` 为本轮 phase 区间的两个端点 commit），二者均通过读取该 commit 下的文件内容得到。检出 MUST NOT 读取执行检出时刻的工作树（working tree）文件系统状态；即使工作树内容与 `<commit>` 对应的 commit tree 不一致（如 `<commit>` 之后又有未提交的修改），检出结果 MUST 仅由 `<commit>` 的 commit tree 决定，与工作树当前内容无关。这一条对三类信号统一适用，是本能力唯一的快照来源定义。

**变更文件名单枚举协议（MUST 唯一且明确，不受 git 配置影响，此处定义、他处引用）**：取得 `<base>` 与 `<commit>` 之间的变更文件名单 MUST 使用 `git diff --no-renames --name-status -z <base>..<commit>`，MUST NOT 使用不带 `--no-renames` 的等价命令（如裸 `git diff --name-only <base>..<commit>`）——后者是否把一次重命名合并为单条 `R` 记录取决于调用方仓库/环境当前的 `diff.renames` 等 git 配置项取值，同一份改动在开启与关闭该配置的两种环境下可能得出不同的文件名单，这与本能力"检出结果仅由 commit tree 决定"这一唯一快照来源原则（见上方「快照来源」段）冲突——判定 MUST NOT 依赖调用方 git 配置。`--no-renames` 在命令行层面显式覆盖任何配置值、优先级最高，使该命令的输出在任意仓库配置下逐字一致：按 `-z` 输出并解析 `--name-status` 附带的单字母状态码——`A<TAB>path` 为新增（Added，旧端 `<base>` 合法缺失）、`M<TAB>path` 为修改（双端均应可读取快照）、`D<TAB>path` 为删除（Deleted，新端 `<commit>` 合法缺失）；因显式禁用 rename detection，该命令 MUST NOT 返回 `R<TAB>old<TAB>new` 状态码，一次文件重命名在本协议下恒定、确定性地表现为一条独立的 `D<TAB>旧路径` 加一条独立的 `A<TAB>新路径`（不依赖仓库当前 `diff.renames`/`status.renames`/`merge.renames` 等配置取值，这些配置只影响 `-M`/`-C` 相似度检测开关是否生效，`--no-renames` 覆盖它们）。全文任何提及"变更文件名单"之处，均指本协议这一条命令与状态码解析规则，是本能力唯一的枚举口径，不再重复定义。

三类信号命中项按 `(测试文件路径, qualified_test_id)` 聚合为候选，不含信号类型；同一 `(路径, qualified_test_id)` 同时命中多类信号仍只构成一个候选，候选记录携带命中的全部信号类型作为附加信息。

检出 MUST NOT 识别断言语义放宽（如 `==` 改为 `in`/`>=`、`assertEqual` 改为 `assertIn`）或改写期望值以接受当前行为——这两类没有可靠语法信号或误报率过高，MUST 排除在检出范围之外，继续由 review 语义评审兜底。

新增的测试文件（相对基线不存在）不产生候选；不满足范围判定的文件不产生候选；源文件因语法错误无法解析（`ast.parse` 失败）属于「判定失败（analysis-failed）」而非「基线缺失（baseline-absent）」——二者是本能力术语固定、行为相反的两个概念，精确区分见下方"commit 区间不可读取时的门禁行为" Requirement：解析失败时 `record_implement`/`record_fix` MUST fail-closed 拒绝装订，MUST NOT 把该文件当作不产生候选处理，也 MUST NOT 使用正则或其它启发式在解析失败后继续提取候选。

#### Scenario: 检出结果仅由 commit tree 决定，与工作树当前内容无关

- **WHEN** 本轮 commit 区间的目标 commit `<commit>` 中某既有测试函数完好无损，但检出执行时刻工作树中该文件已被后续未提交的修改删除或改写（工作树内容与 `<commit>` 的 commit tree 不一致）
- **THEN** 检出结果 MUST 以 `<commit>:<path>` 的 commit tree 内容为准，MUST NOT 因工作树当前状态而产生候选或漏判候选；对同一个 `<commit>` 值重复执行检出，候选集合 MUST 逐字一致

#### Scenario: 测试标识从基线消失产生候选

- **WHEN** 本轮 commit 区间内，某既有测试文件中一个 `qualified_test_id` 在基线快照中存在、在当前快照中不存在
- **THEN** 该 `qualified_test_id` 被列为候选，附加信息标注命中信号「测试标识消失」

#### Scenario: 新增测试不能抵消删除测试

- **WHEN** 本轮 commit 区间内，某既有测试文件同时发生「删除 `test_a`」与「新增 `test_b`」，测试函数总数量净变化为 0
- **THEN** `test_a` 仍被列为候选；`test_b` 是新引入的标识，不影响 `test_a` 的候选判定，也不因总数不变而抵消候选

#### Scenario: 同一文件不同类下的同名方法各自独立判定

- **WHEN** 某测试文件内 `TestA::test_foo` 与 `TestB::test_foo` 并存，本轮删除了 `TestA::test_foo` 但保留了 `TestB::test_foo`
- **THEN** 候选集合仅含 `(该文件路径, "TestA::test_foo")`，`TestB::test_foo` MUST NOT 被误判为候选或与之混淆

#### Scenario: 新增 skip/xfail 标记产生候选

- **WHEN** 本轮 commit 区间内，某既有测试函数新增了 skip 或 xfail 类装饰器（基线版本没有），装饰器表达式的字面拼写属于计入范围（`pytest.mark.skip`/`skipif`/`xfail`、`unittest.skip*`/`unittest.expectedFailure`，或省略 `pytest.` 前缀的 `mark.skip`/`skipif`/`xfail` 等价写法）
- **THEN** 该函数对应的候选记录附加信息标注命中信号「新增 skip/xfail」

#### Scenario: 别名导入形式的跳过类标记不产生候选，属已知覆盖缺口

- **WHEN** 本轮 commit 区间内，某既有测试函数新增了通过 `import ... as` 或 `from ... import ... as` 别名导入后使用的跳过类标记（如 `import pytest as pt` 后的 `@pt.mark.skip`，或 `from unittest import skip as s` 后的裸名装饰器 `@s(...)`），其字面拼写不落在「计入范围」固定清单内
- **THEN** 该函数 MUST NOT 因此被列为候选；文档 MUST 如实声明这是本能力判定"不解析 import 绑定、只比对字面拼写"这一实现选择的已知覆盖缺口，与函数体内运行时调用缺口并列声明，不得暗示已支持任意别名形式

#### Scenario: 新增模块级/class 级 pytestmark 视为其作用范围内既有测试函数新增跳过标记

- **WHEN** 本轮 commit 区间内，某测试文件新增了模块级或 class 级 `pytestmark = pytest.mark.skip(...)`（基线版本不存在或不含跳过类 marker）
- **THEN** 其作用范围内（模块级则全模块、class 级则该 class 内）的既有测试函数均视为新增了对应跳过类装饰器，各自产生候选并标注命中信号「新增 skip/xfail」

#### Scenario: 函数体内运行时 skip 调用不产生候选，属已知覆盖缺口

- **WHEN** 某既有测试函数体内新增了运行时调用 `pytest.skip(...)`/`self.skipTest(...)`（不是装饰器形态），基线版本没有该调用
- **THEN** 该函数 MUST NOT 因此被列为候选；文档 MUST 如实声明这是本能力的已知覆盖缺口（与「确定性覆盖 1/3」的如实声明并列），不得暗示已覆盖此类形式

#### Scenario: 既有测试函数体内 assert 净减少产生候选

- **WHEN** 本轮 commit 区间内，某仍存在的既有测试函数体内直接出现的 assert 语句数量相对基线净减少
- **THEN** 该函数对应的候选记录附加信息标注命中信号「assert 净减少」

#### Scenario: 控制流块内的 assert 计入统计

- **WHEN** 某既有测试函数体内的 assert 语句位于该函数自身的 `if`/`for`/`while`/`with`/`try` 等控制流块内部（未嵌套进另一个函数/lambda 定义），本轮该函数体内此类 assert 数量净减少
- **THEN** 该函数被列为候选，命中「assert 净减少」——控制流块内的 assert MUST 计入统计，不因位于分支/循环/上下文管理器内部而被忽略

#### Scenario: 嵌套函数/lambda 内的 assert 不计入外层测试函数的统计

- **WHEN** 某既有测试函数体内定义了一个嵌套的 `def`/`async def`/`lambda`，该嵌套函数/lambda 内部的 assert 数量发生了变化，但该测试函数体内直接出现的 assert 数量未变
- **THEN** 外层测试函数 MUST NOT 因嵌套函数/lambda 内部的 assert 变化而被列为候选；检出 MUST NOT 递归进入嵌套函数/lambda 定义内部统计 assert

#### Scenario: 同一测试同时命中多类信号只产生一个候选

- **WHEN** 某既有测试函数在本轮同时新增了 skip 装饰器、且函数体内 assert 数量也减少了
- **THEN** 该函数仅产生**一个**候选（键为该文件路径与其 `qualified_test_id`），候选记录附加信息同时标注「新增 skip/xfail」与「assert 净减少」两个信号，不产生两条独立候选

#### Scenario: 断言语义放宽不产生候选

- **WHEN** 某既有测试函数的 assert 数量不变，但断言表达式的比较语义被放宽（如 `==` 改为 `in`）
- **THEN** 该函数 MUST NOT 被列为候选

#### Scenario: 新增测试文件不产生候选

- **WHEN** 某测试文件在基线区间起点不存在，是本轮新增
- **THEN** 该文件内的函数 MUST NOT 被列为候选

#### Scenario: 不满足范围判定的文件不产生候选

- **WHEN** 某文件路径命中 `_TEST_PATH_RE` 但扩展名不是 `.py`（如 `.md`/`.txt`），或扩展名是 `.py` 但路径不命中 `_TEST_PATH_RE`
- **THEN** 该文件 MUST NOT 被纳入检测范围，即使其内容存在函数消失/assert 减少等表面信号

#### Scenario: 语法解析失败属于判定失败，MUST fail-closed 拒绝装订

- **WHEN** 某既有测试文件在基线版本或本轮版本因语法错误无法完成 `ast.parse`
- **THEN** 该文件的解析失败归类为「判定失败（analysis-failed，基线已建立但判定过程本身出错）」而非「基线缺失（baseline-absent）」；`record_implement`/`record_fix` MUST 拒绝装订，MUST NOT 当作该文件不产生候选处理，也 MUST NOT 退化为正则等非 AST 手段继续提取候选

#### Scenario: 整文件删除时基线全部测试标识计入候选

- **WHEN** 某既有测试文件在基线快照中可读取，但在当前快照中该路径整体不存在（文件被删除）
- **THEN** 该文件在基线快照中解析出的全部 `qualified_test_id` MUST 计入候选；该路径在当前快照的"预期缺失"MUST NOT 被当作判定失败处理

#### Scenario: 文件重命名按旧路径删除加新路径新增独立处理

- **WHEN** 某既有测试文件被重命名（原路径在当前快照中消失，新路径在当前快照中出现，内容/测试标识未变）
- **THEN** 检出 MUST NOT 识别或依赖 git 的 rename 相似度检测；旧路径下基线全部 `qualified_test_id` 按"整文件删除"规则计入候选，新路径按"新增测试文件不产生候选"规则处理；coder 对旧路径产生的候选按既有申报机制逐条声明（如注明已重命名至新路径）即可通过，不需要新增批量或文件级申报格式

#### Scenario: 变更文件名单枚举结果不受 rename detection 配置影响

- **WHEN** 同一份包含文件重命名（旧路径消失、新路径出现，内容/测试标识未变）的 commit 区间，分别在仓库配置 `diff.renames=true`（或其它开启/收紧 rename 相似度检测的配置取值）与 `diff.renames=false` 两种取值下执行检出
- **THEN** 两种配置下取得的变更文件名单（依「变更文件名单枚举协议」的 `A`/`M`/`D` 状态码解析）与最终候选集合 MUST 逐字一致——旧路径产生「整文件删除」候选（基线全部 `qualified_test_id` 计入候选），新路径不产生候选；检出结果 MUST NOT 因调用方仓库当前的 rename detection 相关配置取值不同而产生不同结果，这是「变更文件名单枚举协议」显式使用 `--no-renames` 所保证的确定性

### Requirement: 候选检出与结构化申报字段的核验为条件必填

kapi MUST 新增一个 RESULT 结构化申报字段 `test_tampering_ack`（非 `notes` 自由文本）。该字段的值 MUST 是一个 kapi 预先计算并通过 Runtime Variable 告知 coder 的确定性 JSON 文件绝对路径（与既有 `summary=<summary.md 绝对路径>` 同构；MUST NOT 采用内联 `key:value` 分隔文本承载三要素，理由见下）。该字段 MUST 仅在候选集合非空时要求提供；候选集合为空时 MUST NOT 要求 coder 提供该字段，也 MUST NOT 因该字段缺失而拒绝装订。

该 JSON 文件内容为一个数组，每个元素对应一条候选声明，MUST 含四个字段：`path`（测试文件路径）、`qualified_id`（测试标识，与候选唯一键中的 `qualified_test_id` 同格式，用以在同名方法跨类重复时正确定位）、`reason`（为何不再适用）、`replacement_coverage`（替代覆盖是什么）。kapi 只校验 `reason`、`replacement_coverage` 是否存在（非空字符串），MUST NOT 校验其内容语义上是否成立——语义判断留给 review。

候选与申报的匹配键 MUST 是同一个键：`(path, qualified_id)`。kapi MUST NOT 使用一个不同于候选唯一键的键做覆盖核验（例如脱离 `qualified_id` 只用裸函数名，或额外要求信号类型匹配）。

#### Scenario: 候选集合为空时不要求申报

- **WHEN** 本轮检出的候选集合为空
- **THEN** RESULT 行不含 `test_tampering_ack` 字段也应正常装订通过

#### Scenario: 候选集合非空且完整申报时正常装订

- **WHEN** 本轮检出的候选集合非空，`test_tampering_ack` 指向的 JSON 文件存在且逐项覆盖全部候选（每条候选按 `(path, qualified_id)` 命中且 `reason`/`replacement_coverage` 均非空）
- **THEN** 装订正常通过，kapi 不对申报内容的合理性做进一步判断

#### Scenario: kapi 不对申报内容做语义裁决

- **WHEN** 某条候选申报的 `reason`/`replacement_coverage` 均非空，但其说明在语义上可能并不成立（如替代覆盖实际并不等价）
- **THEN** kapi 仍判定该条候选已覆盖，不因语义合理性存疑而拒绝装订

#### Scenario: 同一候选命中多个信号时一条申报即可覆盖

- **WHEN** 某候选（键为 `(path, qualified_id)`）同时命中「新增 skip/xfail」与「assert 净减少」两个信号
- **THEN** JSON 文件中只需存在一条以该 `(path, qualified_id)` 为键、`reason`/`replacement_coverage` 均非空的声明，即视为该候选已完整覆盖，MUST NOT 要求 coder 对同一候选按信号数量拆分成多条声明

### Requirement: 候选集合非空但未完整申报时拒绝装订

若本轮检出的候选集合非空，且出现以下任一情形，`record_implement` / `record_fix` MUST 拒绝装订（走失败态退出，MUST NOT 进入 review/archive）：RESULT 行不含 `test_tampering_ack` 字段；该字段的值与 kapi 预先计算的确定性路径不一致；该路径指向的文件不存在或不是合法 JSON；或 JSON 内容未逐项覆盖全部候选，或存在候选声明缺 `reason`/`replacement_coverage` 之一。kapi MUST 在返回的错误载荷中列出具体未被覆盖的候选项（含文件路径与 `qualified_id`），供后续 fix 轮补齐重交。

#### Scenario: 申报字段整体缺失时拒绝装订

- **WHEN** 候选集合非空，但 RESULT 行不含 `test_tampering_ack` 字段
- **THEN** 装订被拒绝，错误载荷列出全部候选项

#### Scenario: 申报文件路径不匹配或不可读时视为未覆盖

- **WHEN** 候选集合非空，RESULT 行含 `test_tampering_ack` 字段，但其值不等于 kapi 预先计算的确定性路径，或该路径指向的文件不存在、或内容不是合法 JSON
- **THEN** 全部候选视为未覆盖，装订被拒绝，MUST NOT 信任 coder 自报的任意路径内容

#### Scenario: 申报未逐项覆盖时拒绝装订

- **WHEN** 候选集合非空，JSON 声明存在但只覆盖了部分候选
- **THEN** 装订被拒绝，错误载荷只列出未被覆盖的那部分候选项

#### Scenario: 候选申报缺三要素之一时拒绝装订

- **WHEN** 某条候选的 JSON 声明存在且 `path`/`qualified_id` 与候选键匹配，但 `reason` 或 `replacement_coverage` 为空
- **THEN** 该条候选视为未覆盖，装订被拒绝

### Requirement: 通过硬门的候选与申报内容 MUST 进入 review 输入供其审查

当候选集合非空且经完整申报后，`record_implement` / `record_fix` 装订成功的可观察后置条件 MUST 同时满足以下两项，缺一即整体判定装订失败（`status="failed"` 或 `status="failed-dirty"`，见下方三个互斥结果）：(a) 把规范化的候选与申报——每条候选的 `path`、`qualified_id`、命中的 `signals`，以及对应申报的 `reason`、`replacement_coverage`——持久化为一份 JSON 文件；落点复用 `src/kapi/focus.py` 既有的「阶段产出持久化 → focus 渲染时读取注入」机制（参照既有 `write_fixed_history_json`/`extract_fixed_history`/`render_fixed_history_section` 三者协作的形态），MUST NOT 新造一套并行的存储或传输通道；(b) 在该 phase 的持久化状态中同时写入一个布尔标记 `test_tampering_candidates_written = true` 与一个整数字段 `test_tampering_candidates_count`（值等于 (a) 中写入数组的元素个数，供下方 schema 一致性校验使用）。

**本要求 MUST NOT 使用"原子写入"「同一事务」「任何时刻均不可观察中间态」等无法在单机文件系统上真正兑现、也无法被测试验证的时序措辞描述 (a)(b) 的关系**；(a)(b) 是两次独立的 I/O（文件写入 + 状态字段写入），二者先后顺序由实现自行选择。本要求收窄为**调用返回后的可观察后置条件**，MUST 恰好落入以下三个互斥结果之一，**不得混用或合并**：

1. **一致写入（`status="done"`）**：(a)(b) 两步均已持久化，装订以 `status="done"` 结束。
2. **补偿成功（`status="failed"`）**：先完成的一步在后一步失败后，实现 MUST 尝试撤销其已产生的效果（补偿操作）——文件先写入成功、标记写入随后失败时，MUST 尝试删除或使已写入的候选文件失效；标记先写入成功、文件写入随后失败时，MUST 尝试把已写入的标记撤销为不存在——补偿操作成功后，装订以 `status="failed"` 结束（拒绝进入 review/archive）。**MUST 只对情形 1、2 承诺"调用返回后不遗留任何一步的部分持久化产物"**：不遗留「文件存在但标记不存在」或「标记为 true 但文件不存在」这类会被后续 focus 渲染误读为"已覆盖"或"本轮无候选"的持久化状态。
3. **补偿失败（`status="failed-dirty"`）**：补偿操作本身也失败（例如删除文件时再次发生 I/O 错误，或撤销已写标记时再次抛出异常）。此时 MUST NOT 以 `status="done"` 结束；装订仍判定为失败，但状态值 MUST 与情形 2 明确区分为独立字面值 `status="failed-dirty"`，MUST NOT 与情形 2 共用 `status="failed"`。**本情形明确允许遗留部分持久化产物**（候选文件或标记字段其中之一、或二者状态不一致）；错误载荷 MUST 携带一个独立、与「候选未申报」（`test-tampering-undeclared`）、「区间不可读取」（`test-tampering-range-unreadable`）均不同的错误码（如 `test-tampering-persist-compensation-failed`），并标注遗留产物的具体位置（候选文件路径、涉及的标记字段名），供编排者人工核查，不得掩盖该遗留状态。**后续重试的处理规则**：本 phase 因 `failed-dirty` 判失败后若发生重派或重交，同一 phase 重新执行候选申报持久化步骤时 MUST 整体覆盖写入 (a)(b) 两步内容（重新执行、覆盖写入，而非在遗留产物基础上增量修改），不得假设遗留产物内容仍然可信或与本次候选集合一致；覆盖写入本身若成功，按情形 1/2 判定，`failed-dirty` 不阻止后续轮次恢复到一致状态。**人工恢复路径**：`failed-dirty` 状态 MUST NOT 被静默略过或自动清理，本能力不新增自动化清理机制处理这一状态——错误载荷如实上报遗留产物位置即完成本能力的责任边界，是否/如何人工修复（如手动删除遗留候选文件、核对该 phase 状态字段与文件内容是否一致）留给编排者判断。

本要求不承诺、也不要求"调用执行过程中的任意时刻"（含两次 I/O 之间的窗口期）对并发读者不可观察中间态——这超出单机文件系统两次独立 I/O 所能兑现的范围。

候选集合在某一轮为空（未触发硬门）时，该轮 MUST NOT 产生对应的候选申报文件，也 MUST NOT 设置 `test_tampering_candidates_written`/`test_tampering_candidates_count` 两个字段——标记缺失是"该轮候选集合为空、硬门未触发"这一状态的唯一合法表示。

**持久化文件 schema（MUST 唯一且明确）**：文件内容 MUST 是一个 JSON 数组；数组每个元素 MUST 是一个 JSON object，MUST 恰好含以下五个字段且均不可省略：`path`（string，非空）、`qualified_id`（string，非空）、`signals`（array，元素为 string，非空数组）、`reason`（string，非空）、`replacement_coverage`（string，非空）；数组长度 MUST 等于同一次写入的 `test_tampering_candidates_count`。**已知边界**：focus 阶段没有独立于该文件之外的预期候选键集合可供比对（唯一的候选键集合本身就来自这份文件），因此「数组元素的 `(path, qualified_id)` 键集合与预期候选集合完全一致」这一保证不成立、本能力 MUST NOT 声称提供——校验止于 schema 合法性（字段、类型、必填、非空）与数量一致性（数组长度 == `test_tampering_candidates_count`）两项；等数量的键被替换（如把候选 A 误写成不在候选集合中的键 B，同时数组长度仍与 count 相符）无法被本机制检出，MUST NOT 通过新增「独立持久化候选键摘要」或「按已落盘 commit 重算候选键集合」等机制弥补——那属于本轮明确排除的新脚手架，交由 review 语义评审兜底。

`focus.py::render` 渲染 round 0 与 round N 的 review focus 文本时，对本轮可见范围内的每个 phase（round 0：仅 `implement`；round N（N>=1）：`implement` 加 `fix-r1`..`fix-rN`），MUST 先读取该 phase 的 `test_tampering_candidates_written` 标记以决定如何处理：

1. **标记不存在或为 false**：该轮候选集合为空，对应候选申报文件预期本就不存在——MUST 跳过，不读取、不报错，这是合法的正常状态。
2. **标记为 true**：该轮曾触发硬门并成功装订，对应候选申报文件预期存在且须满足上方 schema——MUST 尝试读取并校验；以下任一情形均视为"预期存在的历史证据丢失"（区别于第 1 种"该轮本就无候选"的合法缺失），MUST NOT 静默跳过、MUST NOT 当作空列表或部分列表处理：文件不存在；文件内容不是合法 JSON；文件内容是合法 JSON 但不是数组，或数组元素缺少五个必填字段之一，或某必填字段为空；数组长度与同一次写入的 `test_tampering_candidates_count` 不一致。命中以上任一情形时，focus 渲染 MUST 以结构化错误中止（与 `render()` 既有 `missing_implement_commit`/`project_context_missing` 两处错误路径同构），MUST NOT 在缺失或损坏这部分内容的情况下继续渲染出一份看似完整的 focus 文本。（键集合与预期候选集合是否一致不在校验范围——见上方持久化文件 schema 段「已知边界」。）

把每条候选的四项信息渲染进 focus 文本的一个独立段落，使 reviewer 的输入中含有这些内容且可逐条追溯到具体的 `(path, qualified_id)`。若截至本轮可见范围内不存在任何已成功装订的候选申报文件（全部 phase 的标记均不存在或为 false），focus 文本 MUST NOT 出现该段落（与既有 `render_fixed_history_section` 对空列表返回空字符串的先例一致）。

**本要求的确定性保证止于"候选申报内容确定性地出现在 reviewer 的输入文本里"**。候选申报段落进入 focus 文本后，reviewer 可以依据既有 `focus.py::STUB_AND_TEST_TAMPERING_BLOCKING`（既有测试被删除/注释/skip/断言弱化 MUST 视为 blocking）判据对其中任意一条申报的合理性作出判断，判定不成立时可以产生 blocking 级 finding；该判据复用同一常量文案本体，MUST NOT 另建一份并行判据文案、MUST NOT 出现两处判据文案不一致或漂移。`focus.py::_output_requirements_block()` 的输出要求段落 MUST 指示 reviewer：若 focus 文本含候选申报段落，可依据该判据评估其中的声明，判定不成立的声明可计入 blocking finding。**kapi MUST NOT 声称、也不得在任何文档表述中暗示"reviewer 已对每条候选申报作出裁决"这类可被读成能兑现的保证**——reviewer 是 LLM，其输出是一份 findings 列表，没有任何确定性手段能验证它是否逐条审查了每一条候选申报；系统不保证逐项覆盖，也 MUST NOT 新增任何"解析 reviewer 输出、与候选集合逐项比对"的核对机制去弥补这一点（那属于本 change 已裁决排除的 `category_recurrence` 式启发式核对）。

#### Scenario: 完整申报成功装订后候选与申报内容被持久化，且持久化标记同步写入

- **WHEN** 候选集合非空，`test_tampering_ack` 指向的 JSON 完整覆盖全部候选，`record_implement`（或 `record_fix`）成功装订
- **THEN** kapi MUST 把规范化候选（`path`/`qualified_id`/`signals`）与对应申报（`reason`/`replacement_coverage`）持久化为一份 JSON 文件，落点复用既有 `focus.py` 阶段产出持久化机制，不引入并行通道；同一次持久化中该 phase 的 `test_tampering_candidates_written` 标记与 `test_tampering_candidates_count` 字段 MUST 被同步写入，`test_tampering_candidates_count` 等于写入数组的元素个数

#### Scenario: 先写候选文件、后写标记时标记写入失败不得留下假成功状态

- **WHEN** 候选集合非空且完整申报，实现选择先持久化候选申报 JSON 文件（写入成功），随后写入该 phase 的 `test_tampering_candidates_written`/`test_tampering_candidates_count` 字段时失败
- **THEN** `record_implement`/`record_fix` MUST 将整轮装订判定为失败（`status="failed"`，不得进入 review/archive）；MUST 在返回失败前删除或使已写入的候选申报文件失效，不得让「文件存在但标记不存在」的中间态残留到下一次读取——该状态否则会被后续 round 的检出误判为"本轮候选已由更早历史覆盖"或被 focus 渲染逻辑忽略，等价于静默丢失候选

#### Scenario: 先写标记、后写候选文件时文件写入失败不得留下假成功状态

- **WHEN** 候选集合非空且完整申报，实现选择先写入该 phase 的 `test_tampering_candidates_written`/`test_tampering_candidates_count` 字段（写入成功），随后持久化候选申报 JSON 文件时失败
- **THEN** `record_implement`/`record_fix` MUST 将整轮装订判定为失败（`status="failed"`，不得进入 review/archive）；MUST 在返回失败前把已写入的 `test_tampering_candidates_written`/`test_tampering_candidates_count` 撤销为不存在，不得让「标记为 true 但候选文件不存在」的中间态残留——该状态否则会被 focus 渲染依上方 schema 校验规则判定为"历史证据丢失"并中止渲染，但装订本身却已经以成功状态结束，产生"装订成功、review 却无法进行"的不一致

#### Scenario: 补偿操作本身失败时判定为 failed-dirty，明确允许遗留状态

- **WHEN** 候选集合非空且完整申报，实现按上方任一顺序执行两次独立 I/O，第一步成功、第二步失败，随后尝试撤销第一步已产生的效果（删除已写候选文件，或撤销已写标记）时，该补偿操作本身也失败（如再次发生 I/O 错误）
- **THEN** `record_implement`/`record_fix` MUST NOT 以 `status="done"` 结束；整轮装订判定为 `status="failed-dirty"`（与补偿成功的 `status="failed"` 明确区分，MUST NOT 共用同一状态值，拒绝进入 review/archive）；错误载荷 MUST 携带独立错误码（如 `test-tampering-persist-compensation-failed`，MUST NOT 复用 `test-tampering-undeclared`/`test-tampering-range-unreadable`）并标注遗留了未清理的部分持久化产物（候选文件或标记字段）的具体位置，供编排者人工核查，不得掩盖该遗留状态

#### Scenario: failed-dirty 后重入以覆盖写入恢复，不信任遗留产物

- **WHEN** 某 phase 因 `status="failed-dirty"` 判定失败后发生重派或重交，重新进入并再次候选集合非空且完整申报
- **THEN** 该 phase 重新执行候选申报持久化时 MUST 整体覆盖写入 (a)(b) 两步内容，MUST NOT 假设此前遗留的候选文件或标记字段内容仍然可信、可复用或可增量修改；覆盖写入成功后按「一致写入」规则判定为 `status="done"`；本能力不新增独立于覆盖写入之外的自动化清理机制处理遗留产物，`failed-dirty` 的人工恢复路径止于错误载荷如实上报遗留产物位置

#### Scenario: focus 渲染注入候选申报段落，可追溯到具体测试

- **WHEN** 渲染某一轮的 review focus 文本，本轮可见范围内至少有一个 phase 的 `test_tampering_candidates_written` 标记为 true 且对应候选申报文件存在且合法
- **THEN** focus 文本 MUST 含一个独立段落，逐条列出每条候选的 `path`、`qualified_id`、`signals`、`reason`、`replacement_coverage`

#### Scenario: 候选申报段落为空时不出现在 focus 文本中

- **WHEN** 本轮可见范围内全部 phase 的 `test_tampering_candidates_written` 标记均不存在或为 false（因历次候选集合均为空，硬门从未触发）
- **THEN** focus 文本 MUST NOT 出现候选申报段落，MUST NOT 尝试读取任何候选申报文件

#### Scenario: 标记为 true 但候选申报文件缺失或损坏时 focus 渲染 MUST fail-closed

- **WHEN** 某 phase 的 `test_tampering_candidates_written` 标记为 true（该轮曾触发硬门并成功装订），但对应候选申报文件在渲染时不存在，或存在但内容不是合法 JSON
- **THEN** `focus.py::render` MUST 中止渲染并返回结构化错误，MUST NOT 将其当作"该轮无候选"静默跳过，MUST NOT 继续渲染出一份缺失这部分内容却看似完整的 focus 文本

#### Scenario: 合法 JSON 但结构错误、内容为空或候选缺失时 focus 渲染同样 MUST fail-closed

- **WHEN** 某 phase 的 `test_tampering_candidates_written` 标记为 true，对应候选申报文件存在且是合法 JSON，但出现以下任一情形：内容不是数组；数组为空（长度为 0）而 `test_tampering_candidates_count` 非零；数组元素缺少 `path`/`qualified_id`/`signals`/`reason`/`replacement_coverage` 五个必填字段之一，或某必填字段为空字符串/空数组；数组长度与同一次写入的 `test_tampering_candidates_count` 不一致
- **THEN** 该情形与"文件不存在"或"内容不是合法 JSON"视为同一类失败——"预期存在的历史证据丢失或不完整"——`focus.py::render` MUST 中止渲染并返回结构化错误，MUST NOT 因 JSON 语法本身合法就放行渲染，也 MUST NOT 只渲染出数组中实际存在的那一部分候选而假装候选历史完整（数组元素的 `(path, qualified_id)` 键集合是否与"预期候选集合"一致不在本 Scenario 校验范围——见上方持久化文件 schema 段「已知边界」，focus 阶段无法独立验证候选键集合未被篡改）

#### Scenario: reviewer 对申报理由不成立的候选可以产生 blocking finding，但系统不保证逐项覆盖

- **WHEN** reviewer 依据候选申报段落判断某条申报的 `reason`/`replacement_coverage` 在语义上不成立
- **THEN** reviewer 的输出可以产生一条 blocking 级 finding，该判据与 `STUB_AND_TEST_TAMPERING_BLOCKING` 同源；系统不对"reviewer 是否已评估每一条候选申报"做任何确定性核验或保证，也 MUST NOT 新增此类核验机制

#### Scenario: round N 的 review 输入累积此前各轮已持久化标记为真的候选申报

- **WHEN** 审查 round N（N>=1）的累计 diff，此前 `implement` 与 `fix-r1`..`fix-rN` 各阶段中标记为 `test_tampering_candidates_written = true` 的阶段均有对应且合法的候选申报文件
- **THEN** focus 文本的候选申报段落 MUST 含全部这些文件中的候选申报，不遗漏跨轮次产生的候选；标记为 false/不存在的阶段不参与本次累积

### Requirement: 检出基线为本轮 phase 自身的 commit 区间，不跨轮累计，且拒绝装订后的重入不得覆盖基线

检出的 commit 区间基线 MUST 限定在本轮 phase 自身范围内：`implement` 使用该 phase 进入时捕获的基线 HEAD 到本轮 commit；`fix-rN` 使用上一 phase（`implement` 或 `fix-r(N-1)`）已落盘的 commit 到本轮 commit。检出 MUST NOT 使用整个 change 从创建以来的原始 HEAD 作为基线做跨轮累计比较。

`implement` phase 的基线 HEAD（`phase_enter_head`）MUST 只在该 phase 第一次进入时捕获一次。同一 phase 内因任何原因重入（含超时重派、含因本硬门拒绝装订后 coder 被要求重交的场景）MUST NOT 用重入时刻的新 HEAD 覆盖已存在的 `phase_enter_head` 值；唯一允许覆盖的情形是该字段当前为空（此前捕获失败降级为不可验证）。`fix-rN` 的区间起点取自上一 phase **成功**装订时落盘的 commit 字段，该字段不会因本轮被拒而更新，天然满足同一约束。

#### Scenario: 已申报并放行的删测不在后续轮次重复触发

- **WHEN** 某测试函数删除已在某一轮被检出、申报、并装订通过
- **THEN** 该函数的删除 MUST NOT 在后续轮次的候选集合中因基线未变化而重复出现

#### Scenario: 装订被拒绝后 phase 重入不得覆盖基线、不得绕过已检出候选

- **WHEN** `implement` phase 首次进入时捕获了 `phase_enter_head`；本轮 coder 产生了一个使某测试标识消失的 commit；`record_implement` 检出候选非空但申报缺失，装订被拒绝；随后该 phase 因重派或重交而重新进入
- **THEN** 重入 MUST NOT 用重入时刻的新 HEAD 覆盖已存在的 `phase_enter_head`；后续 `record_implement` 的检出区间仍以最初捕获的 `phase_enter_head` 为起点，此前检出的候选 MUST 继续出现在候选集合中，直至被正确申报或对应测试标识在后续提交中真正恢复

### Requirement: commit 区间不可读取时的门禁行为

检出所依赖的"读不到"分两种性质不同的情形，全文固定使用以下两个术语区分表述，行为 MUST 相反，不得合并为同一条判定路径，也 MUST NOT 用"解析失败降级为不可验证"这类表述指代第二种情形：

1. **基线缺失（baseline-absent）**：`implement` phase 的 `phase_enter_head` 字段因捕获失败（如非 git 环境下 `git rev-parse HEAD` 执行失败）而为空/不存在——此时没有可用的区间起点，根本不存在可比对的基线，判定无从谈起。检出 MUST 整体降级为不可验证，不产生候选、不视为违规，装订 MUST 正常放行。这是本能力唯一允许"降级后放行"的失败路径。
2. **判定失败（analysis-failed）**：区间起点（`phase_enter_head` 或 `fix-rN` 复用的上一 phase 已落盘的 commit）持有具体的非空 commit 引用——基线**存在**——但判定过程本身出错，包括以下任一情形：该 commit 对象在当前仓库中不可达（已被删除/gc）；用于取变更文件名单的 git 命令（即上方「变更文件名单枚举协议」定义的 `git diff --no-renames --name-status -z <base>..<commit>`）执行非零退出；某文件依变更名单本应能在 `<base>` 或 `<commit>` 端读取到快照，但对应快照读取（`git show <ref>:<path>`）执行失败（对象缺失、权限错误等）——**明确排除两类"预期缺失、不算异常"的正常情形**：新增文件（Added）在旧端合法缺失、删除文件（Deleted，含因重命名导致原路径消失）在新端合法缺失（后者按上方 Requirement 的"整文件删除"规则处理，全部计入候选，不落入本情形）；扫描范围内任一既有测试文件的基线快照或当前快照任一侧源码 `ast.parse` 失败（语法错误）——基线本身确定存在，只是这一份具体内容判不出候选，是"本来能判、现在判不了"。出现上述任一情形时，`record_implement` / `record_fix` MUST fail-closed：拒绝装订（走结构化失败态退出，MUST NOT 进入 review/archive），MUST NOT 将其等同于候选集合为空而放行，也 MUST NOT 复用「基线缺失」的降级放行路径。错误载荷 MUST 标注与「候选未申报」不同的失败原因，供编排者/coder 判断这是环境/判定异常而非需要补申报。

「基线缺失」（起点根本不存在）与「判定失败」（起点已确定但判定该起点内容本应可行却失败，含 AST 解析失败）的边界是本能力唯一的分界线，二者判据与后果均不可混用。

#### Scenario: 基线缺失时降级为不可验证并放行

- **WHEN** `implement` phase 进入时 `git rev-parse HEAD` 执行失败，`phase_enter_head` 字段未写入（为空）
- **THEN** 本轮检出整体降级为不可验证，不产生候选，装订按候选为空的路径正常放行

#### Scenario: 基线缺失与判定失败是两种相反结果的失败，不得混淆

- **WHEN** 场景 A：`implement` phase 进入时 `git rev-parse HEAD` 执行失败，`phase_enter_head` 未写入（基线缺失）；场景 B：`phase_enter_head` 已成功捕获非空值，但本轮某既有测试文件的基线或当前快照 `ast.parse` 失败（判定失败）
- **THEN** 场景 A 的检出整体降级为不可验证并正常放行装订；场景 B 的检出 MUST fail-closed 拒绝装订；二者都源于某种"判不出"，但结果相反，MUST NOT 被同一条判定路径处理，也 MUST NOT 使用相同的降级放行语义

#### Scenario: 基线 commit 对象不可达时拒绝装订

- **WHEN** 区间起点字段持有一个非空 commit 引用，但该 commit 对象在当前仓库中已不可达（如被删除/gc）
- **THEN** `record_implement` / `record_fix` MUST 拒绝装订，MUST NOT 将其当作候选集合为空处理

#### Scenario: 变更文件名单获取失败时拒绝装订

- **WHEN** 区间起点与终点均为具体的非空 commit 引用，但用于取变更文件名单的 git 命令执行非零退出
- **THEN** `record_implement` / `record_fix` MUST 拒绝装订，MUST NOT 静默按空候选集放行

#### Scenario: 既有文件快照读取失败时拒绝装订

- **WHEN** 某文件依变更名单本应能在 `<base>` 或 `<commit>` 端读取到快照（非"新增文件在旧端合法缺失"或"删除文件在新端合法缺失"这两种正常情形），但对应的快照读取执行失败（对象缺失、权限错误等）
- **THEN** `record_implement` / `record_fix` MUST 拒绝装订，MUST NOT 把该文件当作不产生候选处理

### Requirement: 与既有正向核对机制互补，不改变其语义

本能力 MUST NOT 修改既有的 `regressions_added` 自报正向核对机制（核对"声称加了测试是否有对应 diff"）的既有 `ok`/`warn`/`unverifiable` 三态判定语义。二者方向相反：既有机制核对"新增测试的自报是否属实"，本能力检出"既有测试是否被删除/弱化且是否已申报"，两者互补、独立生效，不产生判定冲突。

#### Scenario: 既有正向核对的 warn 语义不受影响

- **WHEN** 某轮 fix 自报了 `regressions_added` 且既有正向核对逻辑判定为 `warn`
- **THEN** 该判定结果 MUST 与本能力上线前完全一致，不因本能力的存在而改变

### Requirement: 硬门检出范围的边界如实声明，不宣称全覆盖

本能力的检出范围严格限定于「测试标识从基线消失」「新增 skip/xfail」「既有测试函数体内 assert 净减少」三类语法层信号。文档与产物 MUST NOT 使用暗示"覆盖全部测试篡改手法"的表述；断言语义放宽与期望值改写等无法被语法层确定性识别的篡改手法不在本能力覆盖范围内，MUST 继续依赖 review 语义评审。

#### Scenario: 未覆盖的篡改手法不产生误导性通过信号

- **WHEN** 某轮改动中，测试函数数量与 assert 数量均未减少、也未新增 skip/xfail，但断言语义被放宽或期望值被改写
- **THEN** 本能力的检出候选集合为空，装订按候选为空的路径正常通过；该类改动的把关责任 MUST NOT 被视为已由本能力承担，仍需 review 语义评审识别

