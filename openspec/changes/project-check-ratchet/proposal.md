# Proposal: Project Check Ratchet（项目级确定性检查自进化引擎）

## 1. 背景与核心洞察

受 Lauren Tan（Grok Bot 工程负责人）的工程哲学 **"Turn Every Correction Into a Check"** 与 **"Spend Tokens on Verification, Not Generation"** 启发，结合 Kapi 现有架构的实证分析，我们识别出当前 AI 编码自进化体系中的一个核心断层：

1. **现有 `kapi learn`（Remember + Improve）过于沉重，定位不匹配单项目高频迭代**：
   - `src/kapi/v3/evolution.py` 与 `experience.py` 面向**跨任务概率性经验（Skill/Prompt 卡片）**，依赖 SQLite 账本、多任务独立来源累积、A/B/C 三组同配置对照试验与预算租约。
   - 对于长期迭代的真实业务仓库，每次 Review 揪出的具体工程缺陷（越界调用、漏传字段、危险模式、竞态边界）不需要跑昂贵的 A/B/C 实验——它需要的是**立刻沉淀为 0-Token 执行的确定性机械检查（Check）**，并在后续每一次需求提交时强制拦截，做到“犯过的错永不再犯”。
2. **现有 `lessons.py` 停留在散文层**：
   - `kapi lessons record` 已能从 `fix-rN` 提取 `categories_scanned` 与 `regressions_added`，但最终只落盘为 `lessons.md` 散文。散文属于概率性提示（LLM 上下文一长即遗忘或绕过），无法提供确定性证据。
3. **Kapi 底座已就绪，缺一条最强效果的端到端棘轮闭环**：
   - Kapi 自身已验证过 AST 结构不变量（`tests/test_structural_invariants.py`）、声明式校验与 SHA-256 路径锁定（`src/kapi/v3/verify_recipes.py`）、防测试篡改门禁（`src/kapi/test_tampering.py`）和双路异源评审（`src/kapi/review.py`）。将它们升级打通，即可形成真正的**项目级确定性自进化棘轮（Project Check Ratchet）**。

## 2. 双轨自进化定位（严格守 `CLAUDE.md` 与 `docs/principles.md` 边界）

| 维度 | 轨道 A：`kapi learn`（既有） | 轨道 B：`kapi checks` / Project Check Ratchet（本提案） |
| :--- | :--- | :--- |
| **进化对象** | 跨任务软性工作方法（Skill / Prompt 经验） | 单项目硬性确定性防线（类型 / `ast-grep` / AST 不变量 / 回归测试） |
| **验证方式** | 离线多任务统计 + A/B/C 对照试验（重） | Red-Before-Green 机械复现 + 阳性对照 + 异源复审（快、确定性） |
| **运行成本** | 注入 Prompt 消耗 Token | **0 Token（纯本地 CPU 执行）**，毫秒~秒级拦截 |
| **存放位置** | Kapi 私有数据库 | **目标项目仓库内**（`.kapi/checks/` + `tests/invariants/` + `.kapi/verify.toml`） |
| **Kapi 职责** | 经验抽取、对照、账本与注入 | 跨项目通用的**提案契约、Red→Green 机械验真、防篡改门禁与棘轮编排**（不塞入任何具体项目业务规则） |

## 3. Buro 拍板的 5 项核心架构决策（最强效果导向）

1. **零逃逸触发门槛（Zero-Escape Evaluation）**：
   - 每一条 `in_scope=true` 的 Blocking Finding（`critical`/`high`）都**必须**由异源 Reviewer 给出结构化 `check_proposal`（指明防线层级 L1~L4 与目标模式），或显式填写受限枚举 `skip_check_reason`（仅允许 `one-off-typo` / `external-service-behavior` / `pure-aesthetic`）。
   - 同时支持从 `kapi telemetry` 跨 run 统计中，将重复出现 ≥ 2 次的 `medium` advisory 自动升级为待沉淀的 Check 候选。
2. **四层确定性防线全栈覆盖（优先消灭整类错误）**：
   - **L1（类型 / API 收口）**：通过严格类型或 API 封装让错误代码无法编译/表达。
   - **L2（跨语言 AST 静态规则）**：默认采用 **`ast-grep`（`sg`）** 作为跨语言（TS/JS/Python/Go/Rust）统一引擎，规则存于目标仓库 `.kapi/checks/rules/*.yml`，自带正反例 fixture（`sg test` 离线验真）；同时原生兼容 `ruff` / `eslint` / `semgrep` 自定义规则。
   - **L3（跨文件结构不变量测试）**：存于目标仓库 `tests/invariants/`，用轻量 AST/契约反射校验跨文件一致性。
   - **L4（回归测试 / 属性测试）**：覆盖运行时业务语义、边界条件与并发竞态。
3. **三道机械闸门 + 异源审阅自动晋升（零人工摩擦、守不变量 1）**：
   - 彻底解决“犯错的 Coder 自己写假绿 Check”的 Goodhart 风险：
     - **闸门 A（Red-Before-Green 机械证伪，防假红/假绿）**：Kapi 在隔离 worktree 自动 checkout 修复前 `base_commit`，仅叠入新增 Check 文件，**机械证实目标缺陷在修前必红**（严格区分真实断言/规则命中与 `ImportError`/`SyntaxError`/环境报错，后者一律判 `red_invalid_error` 拒绝；若为全新文件上的新规则，则走 `proof_mode="fixture_red"` 强制正反例 fixture 验真）；在 `fix_commit` 上**机械证实必绿（exit == 0）**。
     - **闸门 B（阳性对照与性能护栏）**：静态规则必须通过 `sg test`（含至少 1 个合法对照样本不误报）；动态/结构 Check 连续运行 3 次零波动（0 flake）；单条 L2 规则 < 200ms，全套增量耗时 ≤ 5%。
     - **闸门 C（异源 Reviewer 复审）**：异源 Reviewer 独立审查 Check 是否过拟合、是否应升维（如 L4→L2），`blocking == 0` 即通过原子事务登记至 `.kapi/checks/manifest.toml` 并追加至 `.kapi/verify.toml` 的 `protect_paths`（由 `verify_recipes.py` 派生 `protected_paths` SHA-256 锁死）。
4. **全层防语义弱化（Check-Tampering Gate v2）+ 显式退役协议**：
   - 扩展 `test_tampering.py` 的防线到所有项目级 Check：普通业务需求中严禁删除规则、将 `severity: error` 降为 `warning`、扩大 `ignores/excludes`、或篡改 `.kapi/verify.toml` / `.kapi/checks/`。
   - **防线单向递增，但规则允许合并、升级与退役**：退役/合并必须显式走 `kapi checks retire` 或 `check_retire_ack`，提供 `superseded_by` 或需求变更证据，并经异源 Reviewer 审批。
5. **Token 算力重配（Spend Tokens on Verification）**：
   - 历史已知错误全部交由 0-Token 确定性棘轮在 `verify_recipes` 阶段秒杀；
   - 将高智商模型 Token 集中投向：**双路异源评审（Compliance + Adversarial）**、**缺陷→整类规则的抽象升维（L4→L2/L3）** 与 **运行时/行为级 Command Gate 验收**。

## 4. 量化 Pass/Fail 验收红线

任一指标不达标即视为方案/实现 Fail：
- **真有效性**：已有文件缺陷的新 Check 在 `base_commit` 上 100% 触发正向断言/规则命中失败（`proof_mode="base_red"`），全新文件上的新规则在隔离负例样本上 100% 命中失败（`proof_mode="fixture_red"`）；所有 Check 在 `fix_commit` 上 100% 通过（Green）；伪造的“恒绿 Check”或因 `ImportError`/`RuntimeError` 误红的 Check 必须 100% 被闸门 A 拦截拒绝。
- **防篡改闭环**：Coder 在后续业务 change 中尝试删除规则、降级 `severity`、追加 `ignore` 或篡改 `verify.toml` 时，100% 被 Check-Tampering v2 + `protect_paths`（派生 `protected_paths`）SHA-256 校验阻断。
- **防误报与稳定性**：每条 L2 `ast-grep` 规则自带 ≥ 1 阳性对照与 ≥ 1 阴性对照且 `sg test` 全绿；动态 Check 连续 3 次零波动。
- **性能护栏**：单条 L2 规则执行 < 200ms；全量 verify 增量耗时 ≤ 5%；单条 Check 超时严格 Fail-Closed。
- **边界纯净度**：`src/kapi/` 中不包含任何针对单一业务项目的规则文本，Kapi 自身以“首个试点目标仓”身份在 `.kapi/checks/` 落地至少 3 条真实不变量/静态规则完成自举验证。
