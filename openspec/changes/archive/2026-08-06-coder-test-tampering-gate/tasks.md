## 0. 落点清单（确定性枚举）

以下命令在仓库根（`<worktree-root>`）执行。

```
$ rg -n "RESULT_REQUIRED_KEYS" --type py | wc -l
32
```
32 处匹配，分两类：(a) 定义/校验逻辑本体 6 处（`src/kapi/pipeline.py:1734/1761/1762/1773/1800/1810`）——本 change **不改**这份 frozenset 本体（design：`test_tampering_ack` 是条件必填，MUST NOT 塞进无条件 `RESULT_REQUIRED_KEYS`）；(b) 既有测试对精确键集合的断言 26 处（`tests/test_spec_pipeline.py` 8 处：715/718/724/727/1489/1495/1498/1841/1844；`tests/test_structural_invariants.py` 18 处：8/492/496/500/522/526/557/558/559/562/566/582/606/607/608 等）——本 change 不触碰这些断言，作为"未改动 `RESULT_REQUIRED_KEYS`"的确定性核验依据（任务收尾时重跑这条命令，行数与匹配集合应与本次枚举逐字一致）。

```
$ rg -n "_TEST_PATH_RE" --type py
35:_TEST_PATH_RE = re.compile(r"(?:^|[/_.\-])(test|tests|spec|specs)(?:[/_.\-]|$)", re.IGNORECASE)
158:    return any(_TEST_PATH_RE.search(f) for f in files)
```
2 处，均在 `src/kapi/spec_report.py`。本 change 检出模块**只读复用**该正则（import 或原样复制常量定义，取舍见任务 1），不修改 `spec_report.py` 本体。

```
$ rg -n "def record_implement|def record_fix" --type py
```
匹配 2 处：`src/kapi/pipeline.py:1822`（`record_implement`）、`src/kapi/pipeline.py:2002`（`record_fix`）——本 change 的两个硬门插入点，逐项落地见任务 3。

```
$ rg -n "def _do_phase_enter" --type py
```
匹配 1 处：`src/kapi/pipeline.py:253`——`implement` phase 的 `phase_enter_head` 捕获点，见任务 2。

```
$ rg -n "categories_scanned=|regressions_added=" plugins/kapi/agents/kapi-coder.md
```
匹配 1 处（第 53 行，fix 成功态 RESULT 行示例）；implement 成功态示例在第 48 行不含这两个字段。本 change 需在两处 RESULT 行示例（48 行 implement、53 行 fix）旁新增 `test_tampering_ack` 字段的条件必填说明，见任务 5。

## 1. 检出算法模块

- [x] 1.1 新增失败测试（`tests/test_pipeline.py` 或新文件 `tests/test_test_tampering.py`，与实现模块同名）：给定旧版本文件文本（含 `test_a`/`test_b` 两个函数）与新版本文本（只剩 `test_a`），检出算法返回候选 `[{"path": "path", "qualified_id": "test_b", "signals": ["identifier-vanished"]}]`（键为 `(path, qualified_id)`，判据是集合差集，非函数数量差）
- [x] 1.1a 新增失败测试（**fix round 1 新增，见 finding F4**）：旧版本含 `test_a`/`test_b`，新版本删除 `test_a`、同时新增 `test_c`，函数总数量不变（2 → 2）→ 候选仍含 `test_a`（集合差集判据不受总数不变影响，新增测试不抵消候选）
- [x] 1.1b 新增失败测试（**fix round 1 新增，见 finding F2**）：同一文件内 `TestA::test_foo` 与 `TestB::test_foo` 并存，本轮删除 `TestA::test_foo`、保留 `TestB::test_foo` → 候选仅含 `(path, "TestA::test_foo")`，不误判 `TestB::test_foo`；`qualified_id` 对裸模块级函数（无所属类）取函数名本身，对类方法取 `ClassName::method_name`
- [x] 1.1c 新增失败测试（**fix round 2 新增，见 finding F1**）：构造场景中目标 `<commit>` 的 commit tree 内某测试函数完好，但检出执行时刻的工作树（通过在测试临时目录里额外写入未提交改动模拟）已将该文件内容改为不同状态（如已删除该函数）→ 检出结果 MUST 以 `<commit>:<path>` 的 commit tree 内容为准，不产生候选（验证快照来源是 `git show <ref>:<path>`，不是读工作树文件系统）
- [x] 1.2 新增失败测试：新版本 `test_a` 新增 `@pytest.mark.skip`（旧版本无此装饰器）→ 候选含 `(path, "test_a")`，`signals` 含 `"skip-added"`；`@pytest.mark.xfail` 同理
- [x] 1.3 新增失败测试：`test_a` 函数体内旧版本有 3 条顶层 `assert`，新版本只剩 1 条 → 候选含 `(path, "test_a")`，`signals` 含 `"assert-decreased"`；assert 数量不变或增加 → 不产生候选
- [x] 1.3d 新增失败测试（**fix round 2 新增，见 finding F2**）：`test_a` 函数体内旧版本有 2 条 assert 分别位于 `if`/`for` 控制流块内部，新版本只剩其中 1 条（仍在控制流块内）→ 候选含 `(path, "test_a")`，`signals` 含 `"assert-decreased"`（验证控制流块内 assert 计入统计）
- [x] 1.3e 新增失败测试（**fix round 2 新增，见 finding F2**）：`test_a` 函数体内定义了一个嵌套 `def helper(): assert ...`（或 lambda），旧版本嵌套函数内有 2 条 assert、新版本只剩 1 条，但 `test_a` 自身直接出现的 assert 数量未变 → `test_a` 不产生候选（验证不递归进入嵌套函数/lambda 统计 assert）
- [x] 1.3a 新增失败测试（**fix round 1 新增，见 finding F3**）：`test_a` 同时新增 skip 装饰器且 assert 数量减少 → 只产生**一个**候选（键为 `(path, "test_a")`），`signals` 同时含 `"skip-added"` 与 `"assert-decreased"`，MUST NOT 产生两条独立候选
- [x] 1.4 新增失败测试：函数体内 assert 数量不变但断言表达式从 `==` 改为 `in`（语义放宽）→ **不产生候选**（显式验证 D-1"排除语义放宽"边界，防止实现范围蔓延）
- [x] 1.5 新增失败测试：新增的测试文件（旧版本不存在该文件路径）→ 不产生候选（无"既有"基线可比较）
- [x] 1.6 新增失败测试：非测试路径文件（不匹配 `_TEST_PATH_RE`）即使函数/assert 减少 → 不产生候选
- [x] 1.6a 新增失败测试（**fix round 1 新增，见 finding F6**）：文件路径命中 `_TEST_PATH_RE` 但扩展名非 `.py`（如 `tests/notes.md`）→ 不产生候选；反例：扩展名是 `.py` 但路径不命中 `_TEST_PATH_RE`（如 `src/kapi/foo.py`）→ 同样不产生候选。两个条件必须同时满足才落入检测范围
- [x] 1.7 新增失败测试（**fix round 3 重新定性，见 finding F1**——语法解析失败改属「判定失败（analysis-failed）」，不再是"降级放行"）：旧版本或新版本源码 `ast.parse` 失败（语法错误）→ 检出算法层为该文件返回一个 `parse_error` 标记（不产生候选，也不推断信号，不与候选集合并集）；**MUST NOT** 存在任何正则兜底路径（**fix round 1 明确，见 finding F5**：解析失败没有例外分支，实现中不得出现"AST 失败后改用正则提取"的逻辑）。该标记向上传递给任务 3 的装订层，由装订层统一按「判定失败」类别 fail-closed 拒绝装订（见任务 3.7e），检出算法本身不决定是否放行
- [x] 1.7a 新增失败测试（**fix round 3 新增，见 finding F2**）：某既有测试文件在基线快照中含 `test_a`/`test_b` 两个函数，该文件在当前快照中整体不存在（被删除）→ 候选含 `(path, "test_a")` 与 `(path, "test_b")`，均标注命中「测试标识消失」；旧版本快照解析正常，不触发 1.7 的 `parse_error` 路径
- [x] 1.7b 新增失败测试（**fix round 3 新增，见 finding F2**）：模拟文件重命名——旧路径 `tests/test_old.py`（基线含 `test_a`）在当前快照中不存在，新路径 `tests/test_new.py`（当前快照含 `test_a`，基线中不存在该路径）→ 候选仅含 `(tests/test_old.py, "test_a")`（按整文件删除规则）；`tests/test_new.py` 不产生候选（按既有"新增测试文件不产生候选"规则）；检出逻辑 MUST NOT 尝试关联两个路径或识别其为同一次"重命名"
- [x] 1.2a 新增失败测试（**fix round 3 新增，见 finding F3**）：新版本 `test_a` 新增了带参数的 `@pytest.mark.skipif(condition, reason="...")`（旧版本无）→ 候选含 `(path, "test_a")`，`signals` 含 `"skip-added"`；`@unittest.skipIf(...)`/`@unittest.skipUnless(...)`/`@unittest.expectedFailure` 同理
- [x] 1.2b 新增失败测试（**fix round 3 新增，见 finding F3**）：新版本新增模块级 `pytestmark = pytest.mark.skip(reason="...")`（旧版本不存在该赋值），该模块内既有测试函数 `test_a`/`test_b` 均未单独加装饰器 → 候选含 `(path, "test_a")` 与 `(path, "test_b")`，均标注 `"skip-added"`；class 级 `pytestmark` 同理但仅影响候选范围收窄到该 class 内的既有测试方法
- [x] 1.2c 新增失败测试（**fix round 3 新增，见 finding F3，反例**）：新版本 `test_a` 函数体内新增运行时调用 `pytest.skip("reason")`（不是装饰器，旧版本没有该调用）→ **不产生候选**（显式验证"函数体内运行时调用不计入范围"这一已知覆盖缺口）
- [x] 1.2d 新增失败测试（**fix round 5 新增，见 finding F3，反例**）：新版本 `test_a` 新增了通过别名导入使用的跳过类装饰器（如源文件顶部 `import pytest as pt`，`test_a` 新增 `@pt.mark.skip`；或 `from unittest import skip as s`，`test_a` 新增 `@s(...)`），旧版本均无该装饰器 → **不产生候选**（显式验证判定不解析 import 绑定，只按字面拼写匹配固定清单，别名形式落在已知覆盖缺口内）
- [x] 1.2e 新增失败测试（**fix round 5 新增，见 finding F3，反例，验证误判风险的另一侧**）：新版本 `test_a` 新增了字面拼写为 `@mark.skip` 的装饰器，但该文件顶部实际导入的是一个与 pytest 无关的自定义模块（如 `from myproject.utils import mark`）→ 判定按字面拼写命中并产生候选（`signals` 含 `"skip-added"`）——这是字面拼写匹配策略的已知误判代价（非漏判），测试用于确认实现确实按字面拼写而非符号解析工作，而非验证"该行为正确"
- [x] 1.8 落地检出算法模块（函数名/文件落点由实现时按仓库既有组织风格选定，复用 `spec_report.py::_TEST_PATH_RE` 常量并附加 `.py` 扩展名判定，MUST NOT 重新定义一份不同正则；候选数据结构以 `(path, qualified_id)` 为唯一键，`signals` 为该键命中的信号类型集合；整文件删除按基线快照全部标识计入候选，MUST NOT 特殊识别 rename；skip/xfail 判定按装饰器表达式字面拼写与固定清单匹配、MUST NOT 解析 import 绑定/别名，含模块/class 级 `pytestmark` 展开，MUST NOT 识别函数体内运行时调用；解析失败返回 `parse_error` 标记，不产生候选，不在算法层决定放行/拒绝）
- [x] 1.9 运行 1.1-1.7（含 1.1a/1.1b/1.2a/1.2b/1.2c/1.2d/1.2e/1.3a/1.6a/1.7a/1.7b）新增测试全量确认通过

## 2. `implement` phase 基线捕获：`phase_enter_head`

- [x] 2.1 新增失败测试（`tests/test_pipeline.py`）：`_do_phase_enter(p, seq, "implement")` 首次调用后，`state.json` 中 `phases["implement"]["phase_enter_head"]` 等于该次调用时 `git rev-parse HEAD` 的输出
- [x] 2.2 新增失败测试：`git rev-parse HEAD` 执行失败（如非 git 仓库，可用 monkeypatch 模拟 subprocess 失败）时，`phase_enter_head` 字段不写入或写入 `None`，`_do_phase_enter` 本身不抛异常、不阻断 phase enter
- [x] 2.3 新增失败测试（**fix round 1 反转，见 finding F7**——上一轮此处要求"按新一次 HEAD 覆盖"经 review 判定为漏洞：若篡改 commit 已产生且首次 record 因缺申报被拒，重入后基线被重置为已包含篡改的新 HEAD，会让下一次扫描候选为空、绕过硬门）：同名 `implement` phase 被重新进入（超时重派、或因本硬门拒绝装订后的重交）时，若 `phase_enter_head` 已存在非空值，`_do_phase_enter` MUST NOT 用重入时刻的新 `git rev-parse HEAD` 覆盖它——保留原值
- [x] 2.3a 新增失败测试（**fix round 1 新增，见 finding F7**）：`phase_enter_head` 当前为空（2.2 场景，此前捕获失败降级为 `unverifiable`）时，phase 重入 MUST 允许重新尝试捕获（这是覆盖的唯一合法情形，因为空值不构成"已建立可能被绕过的基线"）
- [x] 2.3b 新增失败测试（**fix round 1 新增，见 finding F7**，端到端复现）：`phase_enter_head=H0` 首次捕获；coder 产生篡改 commit `C1`（某测试标识消失）；`record_implement` 检出候选非空但 `test_tampering_ack` 缺失，装订被拒绝，`phase_enter_head` 保持 `H0`；phase 重入后 coder 未修复直接重交 `C1`（或在其上继续产生 `C2`）；再次 `record_implement` 时，检出区间仍为 `H0 → 当前 commit`，此前的候选（`C1` 中消失的测试标识）MUST 仍出现在候选集合中，不因重入而消失
- [x] 2.4 落地 `_do_phase_enter` 对 `phase == "implement"` 的 `phase_enter_head` 捕获逻辑（仅在字段不存在或为空时写入），确认不与 `change-wall-clock-budget` 已落地的 `attempt`/`prior_attempts_duration_ms` 字段写入产生冲突（同一段 `mutate()` 内追加，非互斥覆盖）
- [x] 2.5 运行 2.1-2.3（含 2.3a/2.3b）新增测试全量确认通过

## 3. `record_implement` / `record_fix` 装订前硬门

- [x] 3.1 新增失败测试：`record_implement` 在 commit 存在性/祖先链核验通过、真实复跑（若启用）通过之后，若检出候选集合为空 → 正常走 `status="done"` 装订，不要求 RESULT 行含 `test_tampering_ack`
- [x] 3.2 新增失败测试：检出候选集合非空，RESULT 行不含 `test_tampering_ack` → `record_implement` 返回 `{"ok": False, "error": "test-tampering-undeclared", "candidates": [...]}`，`_do_phase_exit(status="failed", ...)`，候选列表含每项 `{"path", "qualified_id", "signals"}`
- [x] 3.2a 新增失败测试（**fix round 1 新增，见 finding F1/F3**）：候选集合非空，RESULT 行含 `test_tampering_ack=<某个不等于 kapi 预计算路径的值>`（或指向不存在的文件、或文件内容不是合法 JSON）→ 视为全部候选未覆盖，拒绝装订，`candidates` 列出全部候选
- [x] 3.3 新增失败测试：候选集合非空，`test_tampering_ack` 指向的 JSON 文件存在且合法，但只覆盖部分候选（如漏了其中一个 `(path, qualified_id)`）→ 同样拒绝装订，`candidates` 只列出**未被覆盖**的那部分（已申报的不重复列出）
- [x] 3.4 新增失败测试：候选集合非空，JSON 声明覆盖全部候选键，但某一条 `reason` 或 `replacement_coverage` 为空字符串 → 该条视为未覆盖，同 3.3 路径拒绝
- [x] 3.4a 新增失败测试（**fix round 1 新增，见 finding F3**）：某候选同时命中 `skip-added` 与 `assert-decreased` 两个信号，JSON 中只有一条以该候选 `(path, qualified_id)` 为键、三要素齐全的声明 → 视为该候选已完整覆盖（不要求按信号数量拆分多条声明）
- [x] 3.5 新增失败测试：候选集合非空，JSON 声明完整覆盖且每条 `reason`/`replacement_coverage` 齐全 → 正常装订通过（`status="done"`），kapi 不校验其内容的合理性（只要非空字符串即通过）
- [x] 3.6 新增失败测试：`record_fix` 对应 3.1-3.5（含 3.2a/3.4a）的等价场景（复用 `implement_commit`/前一 fix 轮 `commit` 作为区间起点，而非 `phase_enter_head`；ACK 文件路径为 `round-{N}.test-tampering-ack.json`）
- [x] 3.7 新增失败测试（**情形一：基线缺失（baseline-absent）**）：候选检出所用区间起点字段本身为空（如 `implement` 的 `phase_enter_head` 因 2.2 场景未写入）→ 该轮检出整体降级为 `unverifiable`（不产生候选、不阻断装订），与既有 `_diff_touches_tests` 的"缺数据不误报"先例一致
- [x] 3.7a 新增失败测试（**fix round 2 新增，情形二：判定失败（analysis-failed）——commit 对象不可达，见 finding F4**）：区间起点字段持有一个非空 commit 引用，但该 commit 对象在当前仓库中不可达（monkeypatch 模拟 `git cat-file -e`/等价探测非零退出）→ `record_implement`/`record_fix` MUST 拒绝装订（`status="failed"`），错误 reason 区别于 `test-tampering-undeclared`（如 `test-tampering-range-unreadable`），MUST NOT 当作候选集合为空放行
- [x] 3.7b 新增失败测试（**fix round 2 新增，见 finding F4；fix round 8 更新命令为「变更文件名单枚举协议」，见 finding F2**）：区间起点与终点均为非空 commit，但取变更文件名单的 `git diff --no-renames --name-status -z <base>..<commit>` 执行非零退出（monkeypatch 模拟）→ 同 3.7a 路径拒绝装订，MUST NOT 静默按空候选集放行
- [x] 3.7f 新增失败测试（**fix round 8 新增，见 finding F2**）：分别在仓库配置 `diff.renames=true` 与 `diff.renames=false` 两种取值下，对同一份含文件重命名的 commit 区间执行检出 → 两种配置下取得的变更文件名单（`A`/`M`/`D` 状态码）与最终候选集合逐字一致；断言实际调用的 git 命令显式带 `--no-renames` 参数（不依赖测试环境当前的 git 全局/仓库配置取值）
- [x] 3.7c 新增失败测试（**fix round 2 新增，见 finding F4**）：变更名单中某文件依状态本应能在 `<base>` 或 `<commit>` 端读取到快照，但对应 `git show <ref>:<path>` 执行失败（非"新增文件旧端合法缺失"的正常情形，如 monkeypatch 模拟对象缺失/权限错误）→ 同 3.7a 路径拒绝装订
- [x] 3.7d 新增失败测试（**fix round 2 新增，见 finding F4，反例**）：新增测试文件（旧端本不存在，diff 状态为 Added）→ 旧端 `git show` 对该文件"失败"是预期的正常情形，MUST NOT 触发 3.7c 的 fail-closed 路径，该文件仍按既有"新增文件不产生候选"规则处理
- [x] 3.7d1 新增失败测试（**fix round 3 新增，见 finding F2，反例**）：删除测试文件（新端不存在，diff 状态为 Deleted）→ 新端 `git show` 对该文件"失败"是预期的正常情形，MUST NOT 触发 3.7c 的 fail-closed 路径，该文件按 1.7a 的"整文件删除"规则处理（基线全部标识计入候选），不是"判定失败"
- [x] 3.7e 新增失败测试（**fix round 3 新增，见 finding F1，重新定性语法解析失败**）：候选检出范围内某既有测试文件被检出算法标记为 `parse_error`（1.7 场景）→ `record_implement`/`record_fix` MUST 拒绝装订（`status="failed"`），错误 reason 与 3.7a/3.7b/3.7c 复用同一失败原因标识（如 `test-tampering-range-unreadable`，因为二者性质相同：本该可判、判不出来），MUST NOT 当作该文件不产生候选处理，也 MUST NOT 当作候选集合为空放行；与 3.7 场景（`phase_enter_head` 未写入的"基线缺失"，MUST 放行）行为相反，两条路径不得合并实现
- [x] 3.8 落地 `record_implement` 装订前调用检出算法 + 申报核验，插入点在 `_should_rerun_tests` 复跑通过之后、`_do_phase_exit(status="done")` 之前；取变更文件名单固定使用「变更文件名单枚举协议」（`git diff --no-renames --name-status -z <base>..<commit>`，MUST NOT 用裸 `--name-only`，见 design.md）；核验逻辑按 `(path, qualified_id)` 同时作为候选唯一键与 JSON 声明匹配键；区分「基线缺失（3.7，降级放行）」与「判定失败（3.7a/3.7b/3.7c/3.7e，fail-closed 拒绝）」两条路径，不得合并实现；删除文件新端合法缺失（3.7d1）按候选产出规则处理，不落入判定失败路径
- [x] 3.9 落地 `record_fix` 同等插入点（含 3.7a/3.7b/3.7c/3.7d/3.7d1/3.7e 等价场景）
- [x] 3.10 运行 3.1-3.7（含 3.2a/3.4a/3.7a/3.7b/3.7c/3.7d/3.7d1/3.7e/3.7f）新增测试全量确认通过

## 4. `test_tampering_ack` 字段：路径预计算与 JSON 声明校验

（本节 **fix round 1 全面重写**，见 finding F1：上一轮内联 `path:func:reason` 格式已判定为结构性缺陷，改用「RESULT 字段携带 kapi 预计算路径 → coder 写 JSON 文件」模式，与既有 `summary=<路径>` 同构。）

- [x] 4.1 新增失败测试（`tests/test_templates.py` 或等价）：渲染 `implement` prompt 时，`base = _paths.base_for(...)` 同一处逻辑计算出 `ack_path = f"{base}/test-tampering-ack.json"`，并作为 `ACK_PATH` Runtime Variable 出现在渲染出的 prompt 文本中，与 `SUMMARY_PATH` 相邻
- [x] 4.2 新增失败测试：渲染 `fix-rN` prompt 时，`ack_path = f"{base}/round-{round_n}.test-tampering-ack.json"`，同样作为 `ACK_PATH` 出现
- [x] 4.3 新增失败测试：`_parse_result_line` 对含 `test_tampering_ack=<ack_path 绝对路径>` 的 RESULT 行正确切出该字段的原始字符串值（复用既有 `key=value` tokenize，路径本身不含空格，不需要新解析器）
- [x] 4.4 新增失败测试：给定候选集合与一个合法 JSON 文件（内容为数组，元素含 `path`/`qualified_id`/`reason`/`replacement_coverage` 四字段），核验函数正确判定"是否逐项覆盖"，返回未覆盖候选列表（含候选键与信号信息，不含已覆盖项）
- [x] 4.5 新增失败测试：JSON 文件内容不是数组、或元素缺字段、或文件本身不是合法 JSON（`json.loads` 抛异常）→ 核验函数将全部候选判定为未覆盖，不抛出未捕获异常
- [x] 4.6 确认 `RESULT_REQUIRED_KEYS["implement"]`/`["fix"]` **不变**（本 change 不将 `test_tampering_ack` 加入无条件必需键集合，任务 0 落点清单的 26 处既有测试断言应保持全绿，不需要修改）
- [x] 4.7 落地 `ACK_PATH` 路径预计算（`templates.py`）与 JSON 声明读取/校验辅助函数（与检出模块同处或紧邻，供任务 3 的核验逻辑调用）
- [x] 4.8 运行 4.1-4.5 新增测试 + 任务 0 落点清单的 `RESULT_REQUIRED_KEYS` 相关 26 处既有测试，全量确认通过

## 5. coder 契约文案

- [x] 5.1 `plugins/kapi/agents/kapi-coder.md` 第 48 行（implement 成功态 RESULT 行示例）与第 53 行（fix 成功态 RESULT 行示例）旁新增 `test_tampering_ack` 字段说明（**fix round 1 更新格式，见 finding F1**）：字段仅在 kapi 检出候选存在时必需；值是 prompt 中 `ACK_PATH` Runtime Variable 给定的确定性绝对路径（不是内联文本）；coder 需在该路径写一个 JSON 数组，每个元素含 `path`/`qualified_id`/`reason`/`replacement_coverage` 四字段（`qualified_id` 格式 `ClassName::method` 或裸函数名）；候选集合为空时不需要写该文件，也不需要出现该 RESULT 字段
- [x] 5.2 确认契约文案与 `coder-no-stub-guardrails` 既有 Guardrails 段落表述不冲突、不重复定义同一约束（本 change 是新增确定性层，不改写既有 prompt 层文案）

## 6. spec.md（本 change 新能力的规格化描述）

- [x] 6.1 撰写 `openspec/specs/coder-test-tampering-gate/spec.md`（write 轮同批产出，见该文件）
- [x] 6.2 `openspec validate coder-test-tampering-gate --type change --strict` 通过

## 7. 候选申报接入 review 输入（fix round 4 新增，见 finding F1；fix round 5 补齐持久化标记与 fail-closed 区分，见 finding F2；收窄承诺边界，见 finding F4；fix round 6 补齐 schema 一致性校验与写入故障注入，见 finding F1/F2）

（本节修复上一轮 spec 语义评审指出的缺口：申报内容被声称"交由 review 裁决"，但此前从未规定 reviewer 能看到或必须评审这些内容。落点复用 `src/kapi/focus.py` 既有的阶段产出持久化 → focus 渲染注入机制，MUST NOT 新造并行通道，详见 design.md「候选申报接入 review 输入」。fix round 5 补充：仅凭"文件是否存在"无法区分"该轮本就无候选"与"预期存在的历史证据丢失"，改为新增持久化标记 `test_tampering_candidates_written` 与文件写入的一步，读取时依据标记分流处理，两种情形行为相反，详见下方 7.4/7.4a/7.5/7.5a。fix round 6 补充：① 合法 JSON 但结构错误/为空/候选缺失此前未被拦截，新增 `test_tampering_candidates_count` 字段与 schema 校验，详见 7.4b/7.5b；② 用"文件写入 + 标记写入两次独立 I/O、第二步失败则撤销第一步产物"替代"同一事务"这类不可测的承诺，新增两种写入顺序的故障注入测试，详见 7.1a/7.1b。）

- [x] 7.1 新增失败测试（`tests/test_pipeline.py`）：候选集合非空且完整申报，`record_implement` 成功装订（`status="done"`）后，`<base>/test-tampering-candidates.json` 存在，内容为 JSON 数组，每项含 `path`/`qualified_id`/`signals`/`reason`/`replacement_coverage`，`signals`/`path`/`qualified_id` 与检出候选一致，`reason`/`replacement_coverage` 与对应 ack JSON 声明一致；同一次装订中 `phases["implement"]["test_tampering_candidates_written"]` 被写入为 `true`，`phases["implement"]["test_tampering_candidates_count"]` 等于数组长度
- [x] 7.1a 新增失败测试（**fix round 6 新增，见 finding F2**）：monkeypatch 使候选申报文件写入成功、随后标记/计数字段写入（`mutate()`）失败 → `record_implement`/`record_fix` MUST 整体判定装订失败（`status="failed"`），且已写入的候选申报文件 MUST 被删除或失效（断言文件不存在，或存在但内容已被判定为不可信/由后续读取路径视为非法），不得让下一次 `_do_phase_exit` 之后的状态出现"标记不存在但文件存在"
- [ ] 7.1b 新增失败测试（**fix round 6 新增，见 finding F2**）：monkeypatch 使标记/计数字段写入成功、随后候选申报文件写入失败 → `record_implement`/`record_fix` MUST 整体判定装订失败（`status="failed"`），且已写入的 `test_tampering_candidates_written`/`test_tampering_candidates_count` MUST 被撤销为不存在，不得让状态停留在"标记为 true 但文件不存在"
- [x] 7.1c 新增失败测试（**fix round 7 新增，见 finding F2；fix round 8 更新为 status="failed-dirty" 三态区分，见 finding F1**）：在 7.1a 或 7.1b 场景基础上，monkeypatch 使补偿操作本身也失败（如删除已写候选文件时再次抛出 I/O 错误，或撤销已写标记字段时再次抛出异常）→ `record_implement`/`record_fix` MUST NOT 以 `status="done"` 结束，仍 MUST 判定为 `status="failed-dirty"`（断言其字面值与 7.1a/7.1b 的 `status="failed"` 不同，不得共用同一状态值）；错误载荷 MUST 含独立错误码（如 `test-tampering-persist-compensation-failed`，与 `test-tampering-undeclared`/`test-tampering-range-unreadable` 均不同）及遗留产物的具体位置（候选文件路径、标记字段名）
- [x] 7.1d 新增失败测试（**fix round 8 新增，见 finding F1**）：在 7.1c 场景产生 `status="failed-dirty"` 且遗留了部分产物后，模拟该 phase 重派/重交并再次候选集合非空且完整申报（本次两步 I/O 均正常成功）→ 候选申报文件与标记/计数字段均以本次写入内容整体覆盖（断言文件内容等于本次候选、不含上一次遗留内容的残留字段），装订以 `status="done"` 结束
- [x] 7.2 新增失败测试：`record_fix` 对应等价场景，落点 `<base>/round-{N}.test-tampering-candidates.json`，`phases["fix-r{N}"]["test_tampering_candidates_written"]`/`test_tampering_candidates_count` 被写入
- [x] 7.3 新增失败测试：候选集合为空（本轮硬门未触发）时，装订成功但不产生候选申报持久化文件（既不写 `test-tampering-candidates.json` 也不写 `round-{N}.test-tampering-candidates.json`），对应 phase 的 `test_tampering_candidates_written`/`test_tampering_candidates_count` 字段也 MUST NOT 被写入（保持不存在）
- [x] 7.4 新增失败测试（`tests/test_focus.py`）：`extract_test_tampering_declarations(base, round_n=0, phase_flags)` 在 `phase_flags["implement"].get("test_tampering_candidates_written")` 为假值（不存在/`false`）时直接返回空列表，MUST NOT 读取 `test-tampering-candidates.json`（即使该文件因残留等原因意外存在也不读取——标记是唯一判据）
- [x] 7.4a 新增失败测试（**fix round 5 新增，见 finding F2**）：`phase_flags["implement"].get("test_tampering_candidates_written")` 为 `true`，但 `test-tampering-candidates.json` 不存在，或存在但不是合法 JSON → `extract_test_tampering_declarations` MUST 抛出一个可辨识的结构化异常（不是返回空列表，不是静默跳过）
- [x] 7.4b 新增失败测试（**fix round 6 新增，见 finding F1；fix round 7 删除子场景 (v)，见 finding F1——键集合与预期集合一致不再是本能力的保证**）：`phase_flags["implement"].get("test_tampering_candidates_written")` 为 `true`，`test-tampering-candidates.json` 存在且是合法 JSON，但分别构造以下子场景，均须 MUST 抛出与 7.4a 同类的结构化异常：(i) 内容不是数组（如是一个 object）；(ii) 数组为空但 `test_tampering_candidates_count` 为非零；(iii) 某元素缺 `path`/`qualified_id`/`signals`/`reason`/`replacement_coverage` 之一，或某字段为空字符串/空数组；(iv) 数组长度与 `test_tampering_candidates_count` 不一致
- [x] 7.5 新增失败测试：`extract_test_tampering_declarations(base, round_n=N, phase_flags)`（N>=1）对 `phase_flags` 中标记为 `true` 的每个 phase（`implement`/`fix-r1`..`fix-rN`）读取对应文件并合并；标记不存在/`false` 的 phase 直接跳过，不尝试读取对应文件
- [x] 7.5a 新增失败测试（**fix round 5 新增，见 finding F2**）：`phase_flags` 中某 fix-rK（1<=K<=N）标记为 `true` 但对应 `round-{K}.test-tampering-candidates.json` 缺失或损坏，其余 phase 标记均正常 → 同 7.4a，MUST 抛出结构化异常，MUST NOT 跳过该轮继续合并其余轮次的结果
- [x] 7.5b 新增失败测试（**fix round 6 新增，见 finding F1**）：`phase_flags` 中某 fix-rK 标记为 `true`，对应文件是合法 JSON 但触发 7.4b 任一子场景的 schema 校验失败，其余 phase 标记均正常 → 同 7.5a，MUST 抛出结构化异常，MUST NOT 跳过该轮继续合并其余轮次的结果
- [x] 7.6 新增失败测试：`render_test_tampering_section(items)`——非空列表渲染出含标题与每条候选四项信息（`path`/`qualified_id`/`signals`/`reason`/`replacement_coverage`）的独立 markdown 段；空列表返回 `""`
- [x] 7.7 新增失败测试：`focus.render` 渲染 round 0 focus 文本时，若 `extract_test_tampering_declarations` 返回非空列表，输出文本中含渲染出的候选申报段落；返回空列表时文本中不含该段落
- [x] 7.7a 新增失败测试（**fix round 5 新增，见 finding F2**）：`focus.render` 渲染时 `extract_test_tampering_declarations` 抛出 7.4a/7.5a（及 fix round 6 新增的 7.4b/7.5b）场景的结构化异常 → `focus.render` MUST 捕获并通过既有 `_io.emit_error(...)` 路径返回结构化错误、非零退出（与 `render()` 内 `missing_implement_commit`/`project_context_missing` 两处既有错误路径同构），MUST NOT 输出一份缺失该段落却看似成功的 focus 文本
- [x] 7.8 新增失败测试：`focus.render` 渲染 round N（N>=1）focus 文本时同 7.7 语义，验证跨轮累积（round 1 与 round 2 各自产生候选申报文件且标记均为 `true` 时，round 2 review 的 focus 文本 MUST 同时含两轮的候选申报内容）
- [x] 7.9 新增失败测试：`_output_requirements_block()` 返回文本中含对候选申报段落的评估指示，且该指示引用的判据文案与 `STUB_AND_TEST_TAMPERING_BLOCKING` 常量逐字一致（断言指示文本内嵌套包含该常量的完整字符串值，不是改写或摘要）；指示文案 MUST NOT 使用"reviewer MUST 对每条申报作出裁决"这类声称可兑现覆盖保证的措辞，只能表述为"可依据判据评估、判定不成立可产生 blocking finding"（fix round 5 新增，见 finding F4，确保指示文案本身不做无法兑现的承诺）
- [x] 7.10 落地（**fix round 7 收窄，见 finding F1/F2；fix round 8 明确三态区分，见 finding F1**）：`record_implement`/`record_fix` 成功装订分支（候选集合非空且完整申报）新增候选申报持久化写入，复用 `write_fixed_history_json` 同构写法；同一分支内写入该 phase 的 `test_tampering_candidates_written = true` 与 `test_tampering_candidates_count = <数组长度>`（候选集合为空时三者均不写入，字段保持不存在）；文件写入与标记/计数写入是两次独立 I/O，实现选定固定先后顺序；契约收窄为调用返回后的可观察后置条件，MUST 落入三个互斥结果之一：① 两步都成功 → `status="done"`；② 第二步失败时 MUST 尝试撤销第一步已产生的效果（删除已写文件，或撤销已写标记字段），撤销成功 → `status="failed"`（对应 7.1a/7.1b，且此状态值不得与③混用）；③ 该补偿操作本身失败时 MUST NOT 以 `status="done"` 结束，判定为独立状态值 `status="failed-dirty"`（对应 7.1c），错误载荷携带独立错误码（如 `test-tampering-persist-compensation-failed`）与遗留产物位置；该 phase 后续重派/重交时须整体覆盖写入两步内容、不信任遗留产物（对应 7.1d）；`focus.py` 新增 `extract_test_tampering_declarations(base, round_n, phase_flags)`（依据 `phase_flags` 中各 phase 的标记分流：标记为假值跳过，标记为 `true` 但文件缺失/损坏/**内容合法但不满足 schema（数组长度与 count 不符、字段缺失为空）**则抛出结构化异常——**不校验候选键集合与"预期候选集合"是否一致，该保证已删除，见上方 schema 段说明**）/`render_test_tampering_section` 两个同构姊妹函数；`render()` 组装 `phase_flags`（从已读取的 `entry["phases"]` 中按 round 0/round N 可见范围取子集，不新增状态读取通道）并调用前者，捕获其抛出的异常并转为 `_io.emit_error(...)` 结构化失败（与 `missing_implement_commit`/`project_context_missing` 同构），成功时接入 `render()` 的 round 0 / round N 段落拼接逻辑（与现有 `fixed_history_md` 拼接同一处，不新增并行拼接路径）；`_output_requirements_block()` 追加对候选申报段落的评估指示，指示文案通过 f-string 直接插值 `STUB_AND_TEST_TAMPERING_BLOCKING` 常量本体，且指示措辞不得声称"reviewer MUST 逐项裁决"
- [ ] 7.11 运行 7.1-7.9（含 7.1a/7.1b/7.1c/7.1d/7.4a/7.4b/7.5a/7.5b/7.7a）新增测试全量确认通过

## 8. 全量回归

- [x] 8.1 `uv run pytest -q` 全量通过（含 1-7 全部新增测试与既有 1200+ 测试无回归）
- [x] 8.2 `rg -n "RESULT_REQUIRED_KEYS" --type py | wc -l` 与任务 0 落点清单枚举结果（32）比对：若数值有变化，须能逐项解释差异来源（例如新增测试文件贡献的匹配行）
