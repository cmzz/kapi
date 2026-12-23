## MODIFIED Requirements

### Requirement: 连续计数与复现判定均只读该 change 自身已落盘的逐轮数据

计算某 category 的连续出现轮数，系统 MUST 只读取该 change 在 state 中已落盘的逐轮 review 结果，MUST NOT 为此目的重新打开或解析任何 `round-*.review.json` 文件。传递给 fix prompt 的信息 MUST 只包含 category 名与连续出现轮数两类结构化事实，MUST NOT 包含任何 review finding 的原始描述、评分依据或评审措辞。

#### Scenario: 计算过程不读取 review.json 原始文件

- **WHEN** 系统计算某轮 fix prompt 的连续计数
- **THEN** 该计算过程的输入完全来自该 change 已落盘的逐轮结构化数据，不涉及对任何 `round-*.review.json` 文件的读取

## REMOVED Requirements

### Requirement: 自报扫描声明的确定性复现检测

**Reason**：近 14 天该检测触发 856 次、跨 6 周触发 1101 次，如此高的复发率证明"fixer 自报某 category 已扫完"这一自报信号本身不可信；继续监管一个不可信的自报信号不产生真实防护价值，只是把噪音进一步放大为强制格式约束。拆除后不再对 fixer 自报做复现检测，也不再据此强制标记该轮自报为未被证实。

**Migration**：不需要数据迁移。该检测原本 MUST NOT 落盘为任何持久化 state 字段（现场重算、纯 telemetry 埋点），移除后没有残留状态需要清理；历史 telemetry 记录保留不动，仅不再产生新记录。`categories_scanned` 自报字段本身（供其它下游消费方使用的原始事实记录）不受影响，继续按原有方式落盘与消费。

### Requirement: 存在复现信号的 category 在下一轮 fix prompt 无条件强制穷举清单

**Reason**：该 Requirement 依赖已拆除的复现检测判定结果作为触发条件，复现检测本身被判定为监管一个不可信信号（见上一条 Requirement 的 Reason），此 Requirement 随之失去存在依据。

**Migration**：不需要数据迁移。「连续同 category 达阈值触发强制穷举落点清单」Requirement（未受本次变更影响）继续提供基于连续出现轮数（不依赖自报复现）的强制穷举清单触发路径，同一 category 若连续多轮反复出现仍会被要求提供穷举清单，只是触发条件不再包含"自报后又复现"这一支路。
