# coder-category-streak-sweep Specification

## Purpose
TBD - created by archiving change fix-prompt-exhaustive-sweep. Update Purpose after archive.
## Requirements
### Requirement: 连续同 category 达阈值触发强制穷举落点清单

渲染某一轮 fix prompt 时，系统 MUST 针对每个在本轮待修复 blocking findings 中出现的 category，从该 change 已落盘的逐轮 review 结果中现场重算其"连续出现轮数"（streak）：从最近一轮 review 起逐轮向前追溯，只要该 category 在该轮 review 判定为 blocking 就计数递增，一旦某轮该 category 未出现即停止追溯（清零重计）。计数 MUST 只使用该 change 已落盘的逐轮确定性数据，MUST NOT 依赖任何自然语言理解或语义归并（category 名以精确字符串匹配判定相同）。

当某 category 的连续出现轮数达到或超过配置阈值时，该 category 对应的 fix prompt 段落 MUST 采用强制穷举格式：逐条列出该 category 涉及的每个已知落点，并标注三态之一——已覆盖 / 新增覆盖 / 确认不可达（附理由）。未达阈值的 category 不受此约束，其 fix prompt 段落格式与本 change 之前的行为一致。

#### Scenario: 连续两轮同 category 达默认阈值

- **WHEN** 某 category 在连续两轮 review 中均被判定为 blocking，且未显式配置阈值（默认阈值为 2）
- **THEN** 渲染下一轮 fix prompt 时，该 category 对应段落要求提供逐条落点清单，且每条须标注"已覆盖/新增覆盖/确认不可达+理由"三态之一

#### Scenario: 中断后清零不触发

- **WHEN** 某 category 在第 1 轮 review 出现、第 2 轮未出现、第 3 轮又出现
- **THEN** 第 3 轮结束后该 category 的连续出现轮数计为 1（不是 3），不达默认阈值 2，不触发强制穷举格式

#### Scenario: 非连续重复仍受既有任意重复规则约束

- **GIVEN** 某 category 在第 1 轮 review 出现、第 2 轮未出现、第 3 轮又出现（连续计数为 1，未达阈值）
- **WHEN** 渲染第 4 轮 fix prompt
- **THEN** prompt 中既有的"category 此前任意轮次出现过即强制枚举全部落点"规则文字保持逐字不变、继续生效
- **AND** 不出现本 change 新增的强制穷举清单格式段落（阈值未达，升级层不触发）

#### Scenario: 未达阈值时 prompt 与现状逐字等价

- **WHEN** 某 change 的所有 category 均未达到配置阈值（含首轮、无历史轮次的情形）
- **THEN** 渲染出的 fix prompt 内容与本 change引入之前的行为逐字等价，不出现强制穷举格式段落

### Requirement: 连续计数与复现判定均只读该 change 自身已落盘的逐轮数据

计算某 category 的连续出现轮数，系统 MUST 只读取该 change 在 state 中已落盘的逐轮 review 结果，MUST NOT 为此目的重新打开或解析任何 `round-*.review.json` 文件。传递给 fix prompt 的信息 MUST 只包含 category 名与连续出现轮数两类结构化事实，MUST NOT 包含任何 review finding 的原始描述、评分依据或评审措辞。

#### Scenario: 计算过程不读取 review.json 原始文件

- **WHEN** 系统计算某轮 fix prompt 的连续计数
- **THEN** 该计算过程的输入完全来自该 change 已落盘的逐轮结构化数据，不涉及对任何 `round-*.review.json` 文件的读取

### Requirement: 阈值可配置，默认值为 2

连续出现轮数的触发阈值 MUST 可通过项目级 TOML 配置的 `[coder]` 节配置；未显式配置时默认阈值为 2。系统 MUST NOT 为此新增命令行参数，MUST NOT 将该配置项写入 `openspec/project.md` 一类的项目级约定文档。

#### Scenario: 未配置时使用默认阈值

- **WHEN** 项目未在 `[coder]` 节配置连续阈值
- **THEN** 系统按阈值 2 判定是否触发强制穷举格式

#### Scenario: 显式配置阈值改变触发点

- **WHEN** 项目在 `[coder]` 节显式配置连续阈值为 3
- **THEN** 某 category 连续出现 2 轮时不触发强制穷举格式，连续出现 3 轮时触发

