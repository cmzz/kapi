# wall-clock-budget-gate Specification

## Purpose
TBD - created by archiving change change-wall-clock-budget. Update Purpose after archive.
## Requirements
### Requirement: 累计墙钟预算门禁只作用于 phase 之间

系统 MUST 提供一个确定性查询，返回某个 change 迄今为止已落盘的全部 phase 累计执行时长（implement / review-rN / fix-rN / archive）与当前配置的墙钟预算的比较结果。累计时长超过预算时，MUST 阻止该 change 进入下一个尚未开始的 phase；MUST NOT 中止当前正在执行的 phase——已经开始执行的 phase 允许正常跑完。

#### Scenario: 累计未超限时正常进入下一 phase

- **WHEN** 某 change 已落盘的全部 phase 累计执行时长小于配置的墙钟预算
- **THEN** 系统判定为未超限，允许该 change 继续进入下一个 phase

#### Scenario: 累计超限时下一 phase 不开始

- **WHEN** 某 change 已落盘的全部 phase 累计执行时长达到或超过配置的墙钟预算
- **THEN** 系统判定为超限，该 change 的下一个尚未开始的 phase MUST NOT 被启动

#### Scenario: 当前正在执行的 phase 不受影响

- **WHEN** 某 change 的某个 phase 已经开始执行，且在该 phase 执行期间累计时长跨过预算阈值
- **THEN** 该已在执行的 phase 不受影响、继续正常执行至完成，超限判定只作用于该 phase 完成之后是否进入下一个 phase

#### Scenario: 门禁适用于每一个尚未开始的 phase，无例外

- **WHEN** 某个尚未开始的 phase 即将被启动——无论它是循环内某一轮修复之后紧随的验证、还是收尾归档的重试尝试，只要它在预算超限判定发生时尚未开始执行
- **THEN** 该门禁同样适用、该 phase 同样 MUST NOT 被启动；系统 MUST NOT 因为该 phase 与前一个已执行的 phase 属于同一控制流片段、或该 phase 是对失败尝试的重试，而将其排除在门禁之外

### Requirement: 同名 phase 的重复尝试各自计入累计（round-3 spec-fix 新增，修复 F1）

累计墙钟预算的统计单位 MUST 是 phase attempt，而非单纯的 phase 名。当同一个 phase 名（如 `implement`、某个具体的 `fix-rN`、`archive`）因失败后重派、失败后重试、或 force-archive 二次尝试而被多次进入时，每一次已结束（无论以成功还是失败收敛）的尝试 MUST 各自贡献其自身的执行时长，且全部计入该 change 的累计值恰好一次；系统 MUST NOT 因同名 phase 被重新进入而丢失此前已结束尝试的时长贡献——即 MUST NOT 让最近一次尝试的记录覆盖并抹去更早尝试已经产生的时长。若权威数据源的既有持久化结构无法同时保留同名 phase 的多次尝试记录，MUST 调整该持久化契约以承载这一要求，不得靠只统计最近一次尝试来近似。

#### Scenario: implement 超时重派后两次尝试时长均计入累计

- **WHEN** 某 change 的 implement phase 第一次尝试因超时被记为失败并重派、第二次尝试随后成功完成
- **THEN** 累计墙钟预算查询结果中的累计值包含第一次与第二次两次尝试各自的执行时长之和，不只是最近一次尝试的时长

#### Scenario: fix 轮次失败后重试各自计入累计

- **WHEN** 某 change 在同一个 fix 轮次编号下，第一次尝试因 fixer 失败被记为失败、重试后第二次尝试完成
- **THEN** 累计墙钟预算查询结果中的累计值包含该轮次全部已结束尝试各自的执行时长之和

#### Scenario: archive 失败后 force-archive 二次尝试计入累计

- **WHEN** 某 change 的首次 archive 尝试失败，随后经决策点触发 force-archive 二次尝试
- **THEN** 累计墙钟预算查询结果中的累计值包含首次失败尝试与二次 force-archive 尝试各自的执行时长之和

### Requirement: 累计墙钟预算范围限定为 implement / review-rN / fix-rN / archive

累计墙钟预算 MUST 只统计 implement、review-rN、fix-rN、archive 四类 phase 的执行时长；spec 生成与 spec 验证相关的 phase（spec 生成、spec 验证初稿、spec 修复轮、spec 验证轮）MUST NOT 计入本预算的累计范围。若该 change 已落盘的 phase 记录中出现任何不属于这四类的 phase 键（无论来自何种原因——历史数据、未来 schema 扩展、或损坏数据），系统 MUST 将其从累计求和中排除，MUST NOT 因其存在而报错，也 MUST NOT 将其计入累计值（round-2 spec-fix 新增，修复 F3）。

#### Scenario: spec 侧 phase 不计入累计

- **WHEN** 某 change 已经完成过若干轮 spec 生成/验证/修复
- **THEN** 这些 spec 侧 phase 的执行时长不出现在该 change 的累计墙钟预算计算结果中

#### Scenario: 范围外 phase 键不计入累计（round-2 spec-fix 新增，修复 F3）

- **WHEN** 某 change 已落盘的 phase 记录中存在不属于 implement/review-rN/fix-rN/archive 四类范围的 phase 键
- **THEN** 该键（及其 `duration_ms` 值，即使数值本身合法）不参与累计求和，也不因其存在而触发查询失败

### Requirement: 墙钟预算默认 8 小时且项目级可配置

系统 MUST 提供一个默认值为 8 小时的墙钟预算；该值 MUST 可通过项目级配置文件显式覆盖；系统 MUST NOT 提供命令行参数来覆盖该值，MUST NOT 将该配置项写入项目级架构说明文档。显式配置的值若不是正数，系统 MUST 拒绝加载并明确报错，不得静默回退为默认值。

#### Scenario: 未配置时使用默认 8 小时

- **WHEN** 项目未显式配置墙钟预算
- **THEN** 系统按 8 小时判定该 change 是否超限

#### Scenario: 显式配置改变触发点

- **WHEN** 项目显式配置墙钟预算为 4 小时
- **THEN** 系统按 4 小时（而非默认 8 小时）判定该 change 是否超限

#### Scenario: 非法配置值拒绝加载

- **WHEN** 项目显式配置墙钟预算为一个非正数（如 0 或负数）
- **THEN** 系统在加载配置时立即报错，不产生任何判定结果，也不静默回退到默认值

### Requirement: 超限收敛为双运行档一致但落点不同的终态

预算超限时，系统 MUST 在自主运行档与交互运行档下均使该 change 停止自动推进、不自动继续下一 phase、不自动完成收尾归档。自主运行档下 MUST 收敛为已跳过状态，不再给予重试机会。交互运行档下 MUST 直接收敛为待人工介入状态，MUST NOT 通过向用户提问的方式征询是否继续运行。

#### Scenario: 自主运行档超限即跳过且不重试

- **WHEN** 某 change 在自主运行档下累计墙钟超限
- **THEN** 该 change 被标记为已跳过状态，不再对该次超限给予重试机会，运行继续处理其余 change

#### Scenario: 交互运行档超限直接待人工介入

- **WHEN** 某 change 在交互运行档下累计墙钟超限
- **THEN** 该 change 被直接标记为待人工介入状态，系统不向用户发起"是否继续"式的提问

### Requirement: 预算耗尽不计入跨 change 系统性阻塞判定

墙钟预算超限（累计时长确已达到或超过预算，判定成功产出）是一个设计内的软阈值命中，MUST NOT 参与"连续多个 change 因同一原因失败即整体中止"的跨 change 系统性阻塞检测。此排除适用于系统性阻塞检测的**全部检测维度**（round-3 spec-fix 明确，修复 F3）——不只是"同一原因连续出现"这一种判定方式，也包括基于已跳过 change 占比的判定：占比统计 MUST 按跳过原因排除因预算耗尽而被跳过的 change，既不计入分子的已跳过计数，也不计入分母的总参与判定数量，使这些 change 如同未被跳过一样、不参与占比计算。此排除只适用于"真实超限"这一类触发；门禁查询本身失败（判定未能成功产出）是另一类独立触发，MUST NOT 比照本条排除——其系统性阻塞检测参与方式见下方「门禁查询失败时 fail-closed，不得放行」Requirement（round-2 spec-fix 补充，修复 F2）。

#### Scenario: 连续多个 change 命中预算不触发整体中止

- **WHEN** 连续多个 change 相继因累计墙钟预算**确已超限**（而非门禁查询失败）而被跳过
- **THEN** 系统不因这一连续模式判定为系统性阻塞、不中止整个运行的剩余部分

#### Scenario: 多个预算跳过后出现一个无关失败仍不会被升级为整体中止（round-3 spec-fix 新增，修复 F3）

- **WHEN** 连续多个 change 因累计墙钟预算确已超限而被跳过，随后另一个 change 因与预算无关的原因（如 implementer 重试耗尽）也被跳过，但排除预算耗尽跳过的 change 之后，这个无关失败在剩余样本中的绝对数量与占比均未达到系统性阻塞检测既有阈值
- **THEN** 系统不因这批混合了预算跳过与一个无关失败的历史判定为系统性阻塞、不中止整个运行的剩余部分——预算耗尽跳过的 change 不参与该占比统计的分子或分母

### Requirement: 预算耗尽必须可观察

预算超限的可观察性由两条职责分离的通道分别兑现，MUST NOT 混为一谈（round-5 spec-fix 重写，修复 F1：此前"状态与原因 MUST 可通过运行状态查询获得"是无条件表述，与终末 phase 跨线后结算检查必须保持纯观测、不触发任何状态收敛的约束直接冲突——若结算检查发现超限却又要求 state 可查到该原因，结算检查事实上就变成了会改写收敛性状态的动作，不再是"纯观测"）：

- **telemetry 通道（覆盖全部跨线情形，通道可用时无例外）**：预算超限发生时，无论是门禁（下一 phase 启动前）拦下推进，还是终末 phase 跨线后的结算检查检测到超限（含跨线后顺利归档、跨线后以其它原因失败收敛两种情形），只要 telemetry 通道可用，系统 MUST 产生一条可被独立查询/统计消费的确定性记录，不依赖任何自然语言自述。这是"预算耗尽必须可观察"这一诉求的真正落点。

  **通道自身失败时的边界（round-7 review 后由人类显式裁决，2026-08-05）**：telemetry 通道自身不可用（emit 抛错，含重试后仍失败）时，本次超限的可观察性如实降级为"无记录"。此降级 MUST NOT 影响门禁的**正确性**——门禁的放行判定只依据 state（权威真相源），与 telemetry 写入成败完全脱钩，因此 telemetry 全不可用时超限仍 MUST 被正确拦截并收敛为"预算超限"（而非"查询失败"、亦非普通 coder 失败）。该降级与本 Requirement 下方结算检查路径已确立的 best-effort 边界一致：同一条 best-effort 旁路通道无法为两处承担不同强度的承诺。MUST NOT 用措辞掩盖该降级、MUST NOT 为此新增独立的可靠回退持久化落点（沿用"不为观测路径引入新持久化机制与新失败面"的既有裁决）。

  裁决背景：round-7 review 的残留 blocking「真实 telemetry 写失败仍会让门禁超限零留痕」经人类判定为**已有裁决之间的不一致**（结算路径接受降级、门禁路径要求无条件），而非实现缺陷——设计倒置后门禁正确性已由回归测试独立验证。本条即为对齐两处措辞，属人类显式 override，不是 blocking 被消解。
- **state 收敛性 reason 字段（有条件、仅在门禁实际阻止推进时）**：仅当累计墙钟预算门禁实际阻止了该 change 进入下一个尚未开始的 phase 时，系统 MUST 在该 change 的运行状态中写入可识别为"墙钟预算超限"的原因标识，可通过对运行状态的常规查询获得。结算检查（纯观测，不阻断已完成的 phase、不触发任何状态收敛）MUST NOT 写入该字段——结算检查即使检测到超限，只要它没有实际阻止任何 phase 的启动（例如 archive 已顺利归档、或该 change 已因与预算无关的原因收敛为其它终态），state 中就不会出现"预算超限"的收敛性 reason；此时该次超限的可观察性完全由上方 telemetry 通道承担，"跨线但已完成归档"的 change 在其运行状态里保持不带预算超限 reason 的既有终态，不冒充一次未曾发生的收敛动作。

为使 telemetry 通道的可观察性在"超限恰好发生在终末 phase 执行期间、之后不再存在下一个尚未开始的 phase 供门禁检测"的情形下依然成立（round-3 spec-fix 新增，修复 F2），系统 MUST 在**每一个已结束的 phase（含终末 archive，无论该 phase 是成功完成还是以失败收敛）之后**，额外执行一次仅用于观测的结算检查：检查发现累计已超限时，MUST 产生一条与门禁触发的超限记录同类但可区分的记录。该结算检查 MUST 是纯观测——MUST NOT 阻断已经完成的 phase、MUST NOT 回滚已产生的归档结果、MUST NOT 触发 auto-decide 收敛或任何状态收敛（含不得写入上方"state 收敛性 reason 字段"）；是否触发状态收敛仍只由下一个 phase 启动前的门禁检测决定（上方 Requirement 不变）。结算检查产生的记录与门禁检测产生的记录 MUST 可区分（不同 reason 或不同字段），不得让"跨线但已顺利收尾"的事件被误统计为"被门禁拦下"。

结算检查自身也可能失败（如运行状态不可读、预算配置加载失败）——此时系统的留痕义务是 **best-effort**（round-5 spec-fix 更正，修复 F2：此前"MUST 产生至少一条记录"是无条件承诺，但留痕所依赖的 telemetry 通道自身也可能失败，无条件承诺无法兑现）：telemetry 通道可用时，系统 MUST 产生至少一条可被独立查询/统计消费的确定性记录，标识"本次结算检查未能成功判定"这一事实本身；该记录 MUST 与"检测到超限"记录、"门禁查询失败"记录均可区分。若该留痕本身也失败（telemetry 通道不可用），系统 MUST NOT 让该失败异常逃逸并影响已经完成的 phase——此时的可观察性降级为"无记录"，这是一个如实承认的 Open Risk（design.md 已记录），MUST NOT 用措辞掩盖或假装该情形不存在，也 MUST NOT 为此新增独立的可靠回退持久化落点。无论结算检查失败是否成功留痕，这条留痕义务 MUST NOT 削弱结算检查的纯观测边界——结算检查自身失败 MUST NOT 阻断已经完成的 phase、MUST NOT 触发 auto-decide 收敛或任何状态收敛。

#### Scenario: 结算检查自身失败时仍产生可查的失败记录（round-4 spec-fix 新增，修复 F8；round-5 spec-fix 更正为 best-effort，修复 F2）

- **WHEN** 某次结算检查在读取累计或比较预算时自身失败（而非检测到真实超限），且用于留痕的 telemetry 通道本身可用
- **THEN** 系统产生一条可被独立统计消费的确定性记录，标识"这一次结算检查未能成功判定"；该记录与"检测到超限"的记录可区分；且该次失败 MUST NOT 阻断已经完成的 phase、MUST NOT 触发 auto-decide 收敛或任何状态收敛

#### Scenario: 结算检查失败且留痕通道自身也失败时可观察性降级为无记录（round-5 spec-fix 新增，修复 F2）

- **WHEN** 某次结算检查自身失败，且系统尝试为这次失败留痕时，用于留痕的 telemetry 通道本身也失败（双重失败）
- **THEN** 系统 MUST NOT 让该留痕失败的异常逃逸并影响已经完成的 phase、MUST NOT 触发 auto-decide 收敛或任何状态收敛；本次事件的可观察性如实降级为"不存在任何可查记录"，这一降级情形已作为已知 Open Risk 记录在 design.md，MUST NOT 通过新增独立可靠回退落点来消除它——结算检查是纯观测路径，不值得为其引入新的持久化机制与新的失败面

#### Scenario: 超限产生可统计记录

- **WHEN** 某 change 累计墙钟预算超限
- **THEN** 存在一条可被独立统计消费的确定性记录标识本次超限事件，记录携带该 change 的累计时长与预算值

#### Scenario: 超限原因可通过状态查询获得

- **WHEN** 某 change 因累计墙钟预算门禁实际阻止其进入下一个尚未开始的 phase 而停止推进
- **THEN** 对该 change 运行状态的查询结果中包含可识别为"墙钟预算超限"的原因标识

#### Scenario: archive 跨线后成功归档仍产生可观测的结算记录（round-3 spec-fix 新增，修复 F2；round-5 spec-fix 补充 state 边界，修复 F1）

- **WHEN** 某 change 的累计墙钟在 archive phase 执行期间跨过预算阈值，但 archive 本身顺利执行完成并成功归档（不存在下一个尚未开始的 phase 供门禁检测）
- **THEN** 系统仍在 archive 结束后通过 telemetry 通道产生一条可识别的结算观测记录，标识本次超限已被检测到；该记录 MUST NOT 阻断已经完成的归档、MUST NOT 回滚归档结果、MUST NOT 触发 auto-decide 收敛；该 change 的运行状态（state）MUST NOT 因这次结算观测而写入"预算超限"的收敛性 reason——它已按既有归档结果正常收敛，可观察性完全由 telemetry 记录承担，不在 state 里留下痕迹

#### Scenario: archive 跨线后失败直接收敛仍产生可观测的结算记录（round-3 spec-fix 新增，修复 F2；round-5 spec-fix 补充 state 边界，修复 F1）

- **WHEN** 某 change 的累计墙钟在 archive phase 执行期间跨过预算阈值，且 archive 本身执行失败、经决策点直接收敛为其它终态（不再存在下一个尚未开始的 phase 供门禁检测）
- **THEN** 系统仍在该 archive 尝试结束后通过 telemetry 通道产生一条可识别的结算观测记录，与门禁检测产生的"预算超限"记录可区分（不同 reason 或不同字段）、不与因 archive 失败本身而产生的决策记录混淆；该 change 运行状态中记录的收敛 reason 反映其实际收敛原因（如 archive 失败本身的原因），MUST NOT 被结算观测覆盖或追加为"预算超限"

### Requirement: 门禁查询失败时 fail-closed，不得放行

当累计墙钟预算查询本身未能成功产出判定结果时（包括但不限于：该 change 的运行状态不可读、序号越界、墙钟预算配置加载失败、查询返回结果缺少必需字段、查询返回结果的字段类型不合法、**该 change 已落盘的 phase 记录中任一属于 implement/review-rN/fix-rN/archive 四类范围内、且已结束（即已记录该 phase 的完成状态）的 phase 缺少 `duration_ms` 字段、或其 `duration_ms` 字段不是合法数值、或为负数**——round-2 spec-fix 扩充最后一类，修复 F3），系统 MUST 将其视为不可放行状态：MUST NOT 因此判定该 change 未超限而允许其进入下一个尚未开始的 phase，MUST NOT 将无法确定的累计值静默折算为 0 或跳过判定后放行。该失败 MUST 落盘为一个与"预算已超限"可区分的、可识别的原因；MUST NOT 被误报、误统计为一次预算超限事件。

门禁查询失败是一类独立于"真实超限"的**基础设施性异常**触发（state 数据本身不可信或损坏），MUST 正常参与"连续多个 change 因同一原因失败即整体中止"的跨 change 系统性阻塞检测，MUST NOT 比照"预算耗尽不计入跨 change 系统性阻塞判定"的排除条款一并豁免（round-2 spec-fix 新增，修复 F2）：预算耗尽是设计内软阈值命中，查询失败是"数据不可信、无法判定"，二者对"基础设施故障不得被静默吞掉"这一目标的含义不同——前者豁免是为了不让一个正常软阈值升级为整条流水线的中止信号，后者若也豁免，则会让重复出现的基础设施故障（state 损坏、配置错误）永远无法升级为需要人工介入的整体中止信号，等同于把该故障静默吞掉。

#### Scenario: 查询失败时下一 phase 不开始

- **WHEN** 累计墙钟预算查询因该 change 的运行状态不可读、序号越界、墙钟预算配置加载失败、查询返回结果缺少必需字段、查询返回结果的字段类型不合法、或某个应计且已结束 phase 的 `duration_ms` 缺失/非法/为负而未能成功产出判定结果
- **THEN** 系统 MUST NOT 允许该 change 进入下一个尚未开始的 phase

#### Scenario: 应计 phase 的 duration_ms 缺失或非法时判定为查询失败（round-2 spec-fix 新增，修复 F3）

- **WHEN** 某 change 已落盘的 phase 记录中，某个属于 implement/review-rN/fix-rN/archive 四类范围内、且已记录为已结束状态的 phase，其 `duration_ms` 字段缺失、或不是合法数值类型、或为负数
- **THEN** 系统 MUST 判定为查询失败，MUST NOT 将该 phase 的贡献值静默视为 0 后继续累加，MUST NOT 因此低估累计值而放行该 change 进入下一个尚未开始的 phase

#### Scenario: 查询失败不误报为预算超限

- **WHEN** 累计墙钟预算查询失败
- **THEN** 该失败被落盘为与"预算已超限"不同的、可识别的原因标识，不被记录或统计为一次预算超限事件

#### Scenario: 查询失败下单次触发的双运行档行为与预算超限一致但原因可区分（round-2 spec-fix 补充限定条件，修复 F2）

- **WHEN** 累计墙钟预算查询在自主运行档或交互运行档下失败，且该失败尚未构成跨 change 系统性阻塞检测判定所需的连续失败模式
- **THEN** 该 change 同样停止自动推进、不自动继续下一 phase、不自动完成收尾归档；自主运行档下收敛为已跳过状态，交互运行档下直接收敛为待人工介入状态且不向用户发起"是否继续"式的提问；两档下落盘的原因标识均与"预算已超限"场景可区分

#### Scenario: 自主运行档下连续查询失败命中系统性阻塞阈值时整体中止（round-2 spec-fix 新增，修复 F2）

- **WHEN** 自主运行档下，累计墙钟预算门禁查询失败在连续多个 change 上重复出现，达到跨 change 系统性阻塞检测判定连续同类失败的阈值
- **THEN** 系统判定为系统性阻塞，整个运行的剩余部分 MUST 中止；该行为与"预算确已超限"被排除在系统性阻塞检测之外的既有约定不冲突——二者是两类不同触发，前者（查询失败）代表基础设施本身不可信，MUST 被允许升级为整体中止，不得被静默吞掉；后者（真实超限）是设计内软阈值命中，MUST 继续被排除在外

