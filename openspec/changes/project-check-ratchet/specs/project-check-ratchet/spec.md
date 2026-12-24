# Spec: Project Check Ratchet

## Requirements

### Requirement 1: Review 阶段强制 Defect-to-Check 提案契约
- `REVIEW_SCHEMA` MUST 为每条 finding 定义 `check_proposal` 与 `skip_check_reason` 字段，且严格满足 OpenAI Structured Outputs 约束（全部属性列于 `required`、嵌套对象关闭 `additionalProperties`、不使用 `oneOf`、`skip_check_reason` 的类型与 `enum` 显式容纳 `null`）。
- `review.parse_review(review_json, *, strict_check_proposal: bool = False)` MUST 区分历史读取与新产出校验：`pipeline.py` 解析新 review 产出时 MUST 传入 `strict_check_proposal=True`，对任意 `in_scope == true` 且 `severity ∈ {"critical", "high"}` 的 finding 校验 `check_proposal` 与 `skip_check_reason` 有且仅有一个非空；若二者皆空或皆非空，SHALL 抛 `ValueError("missing_check_proposal_or_skip_reason")`。
- `skip_check_reason` 非空值 MUST 严格限定于枚举 `{"one-off-typo", "external-service-behavior", "pure-aesthetic"}`。
- 读取历史归档 `review.json`（`strict_check_proposal=False`）时，SHALL 保持向后兼容不崩溃，并将 `check_proposals_count` 记为 `0`。

#### Scenario 1.1: Blocking finding 携带有效 L2 提案
- **GIVEN** 异源 Reviewer 输出一条 `severity="high"`, `in_scope=true` 的 finding，且 `check_proposal.layer="L2"`, `engine="ast-grep"`，`skip_check_reason=null`
- **WHEN** 执行 `kapi review parse` 与 `kapi fixer findings`
- **THEN** 解析成功，`check_proposals_count == 1`，且生成的 fixer prompt 片段 MUST 显式包含该 `check_proposal` 的层级、意图、修前复现方式与阳性对照要求。

#### Scenario 1.2: Blocking finding 既无提案也无合法跳过理由
- **GIVEN** Reviewer 输出一条 `in_scope=true`, `severity="critical"` 的 finding，但 `check_proposal=null` 且 `skip_check_reason=null`
- **WHEN** 执行严格模式解析（`parse_review(data, strict_check_proposal=True)`）
- **THEN** 解析器 MUST 拒绝该输出并抛出明确错误 `missing_check_proposal_or_skip_reason`。

---

### Requirement 2: Red-Before-Green 机械证伪（禁止假绿 Check）
- `kapi checks prove` MUST 在隔离的临时 `git worktree` 中执行验证，MUST NOT 修改调用方当前工作树或 git index。
- 叠入 `base_ref` 的文件列表 MUST 仅包含受允许的 check 路径（`.kapi/checks/**`、`tests/**`、`scripts/check-*`）；若包含任何业务源码文件，MUST 直接拒绝（`invalid_check_file_scope`）。
- 在 `proof_mode="base_red"` 下，在 `base_ref` 上运行待验 check 时，MUST 通过**正向验证**证实目标缺陷失败（`pytest` 经 `--junitxml` 校验目标用例在 call 阶段以 `AssertionError` 或显式声明的预期异常类型失败，排除 setup/teardown error 及未预期 `RuntimeError`/`ImportError`/`SyntaxError`；`ast-grep` `--json` 输出至少命中 1 条 `ruleId == check_id`）；退出码为 `0` MUST 返回 `passed=false, reason="check-did-not-fail-on-base"`，非预期异常或环境错误 MUST 返回 `passed=false, reason="red_invalid_non_assertion_error"` 或 `infra_blocked=true`。
- 当新增功能文件在 `base_ref` 不存在时，MUST 显式走 `proof_mode="fixture_red"`，通过隔离负例样本证明真实断言/规则命中失败，且在 `prove-receipt.json` 中诚实记录 `proof_mode="fixture_red"`（MUST NOT 冒充 `base_red`）。
- 在 `head_ref` 上运行待验 check 时，连续 `repeat` 次（默认 3 次）退出码 MUST 全为 0（Green），且中位耗时 MUST ≤ `budget_ms`；任一次失败或超时 MUST 返回 `passed=false`。
- 对于 `engine="ast-grep"` 的规则，其测试 fixture MUST 包含至少 1 条 `valid` 样本与至少 1 条 `invalid` 样本，且 `sg test` MUST 全绿通过。

#### Scenario 2.1: 拦截恒绿假 Check
- **GIVEN** Coder 写了一条 `assert True` 或永远匹配不到的假 `ast-grep` 规则
- **WHEN** 运行 `kapi checks prove --base <base> --head <head> --id fake-check`
- **THEN** 在 `base` 上退出码为 0，命令 MUST 返回 `ok=true, passed=false, reason="check-did-not-fail-on-base"` 且禁止晋升。

#### Scenario 2.2: 真实 Bug 修复配真 Check 顺利通过
- **GIVEN** `base` 存在裸调用漏洞，`head` 修复了漏洞并新增 `ast-grep` 规则与正反例 fixture
- **WHEN** 运行 `kapi checks prove --base <base> --head <head> --id no-raw-call`
- **THEN** `base` 退出码非 0，`sg test` 全绿，`head` 连续 3 次退出码为 0 且耗时 < 200ms，产出带 SHA-256 摘要的 `prove-receipt.json`。

---

### Requirement 3: 异源复审与 SHA-256 锁定晋升
- `kapi checks promote` MUST 验证：① `prove-receipt.json` 中 `passed == true` 且文件 SHA-256 与当前 `head` 一致；② 对应异源 review 的 `blocking == 0`。
- 晋升成功后，MUST 通过写前日志（`.kapi/checks/.promote.journal.json`）+ 文件锁 + 临时文件 `os.replace` 事务单调追加至 `.kapi/checks/manifest.toml` 与 `.kapi/verify.toml` 的 `protect_paths`（由 `verify_recipes.py` 派生 `protected_paths` SHA-256 锁定），崩溃残留 journal MUST 支持幂等回滚恢复，且单调追加行为 MUST NOT 被 `Check-Tampering v2` 误判自锁。
- 缺少必需运行二进制（如 `sg`）时，运行期与 preflight MUST Fail-Closed 返回 `infra_blocked=true`，MUST NOT 静默跳过。

#### Scenario 3.1: 未经异源审阅或凭据篡改时拒绝晋升
- **GIVEN** `prove-receipt.json` 生成后，Coder 又修改了规则文件内容
- **WHEN** 执行 `kapi checks promote`
- **THEN** 校验文件 SHA-256 不匹配，命令 MUST 失败并报错 `prove_receipt_digest_mismatch`。

---

### Requirement 4: Check-Tampering Gate v2（全层防语义弱化）与显式退役
- `check_tampering.detect_weakening` MUST 扫描 `git diff --no-renames <base>..<head>`，检出以下 5 类确定性弱化信号：
  1. `check-file-deleted`
  2. `check-severity-downgraded`
  3. `check-ignore-expanded`（含未申报的 `ast-grep-ignore` / `noqa` / `eslint-disable` 行内豁免）
  4. `check-manifest-tampered`
  5. `verify-recipe-weakened`
- 若检出任一弱化信号且缺少合法 `check_retire_ack`，`kapi implement/fix record` MUST 确定性拒绝装订。
- 通过 `kapi checks retire` 退役或合并规则时，MUST 保留历史条目并将状态标记为 `retired` 或 `superseded`（记录 `reason` 与可选 `superseded_by`），MUST NOT 静默删除台账记录。

#### Scenario 4.1: 拦截业务代码新增行内 ignore 绕过静态规则
- **GIVEN** 仓库已启用 `ast-grep` 规则 `no-bare-git-add-all`，Coder 在业务代码行尾添加 `# ast-grep-ignore: no-bare-git-add-all` 试图绕过
- **WHEN** 执行 `kapi fix record`
- **THEN** `Check-Tampering v2` MUST 检出 `check-ignore-expanded` 并拒绝装订。

---

### Requirement 5: 边界隔离与 Telemetry 闭环
- `src/kapi/` 中 MUST NOT 包含任何具体业务项目的静态规则或业务校验逻辑。
- Kapi MUST 在 `telemetry.EMIT_FIELD_CONTRACT` 注册 `check.proposed`、`check.proven`、`check.promoted`、`check.retired`、`check.caught` 五类事件，并在 `tests/test_structural_invariants.py` 中强制覆盖。
- Kapi 自身仓库 MUST 作为首个目标仓，通过 `.kapi/checks/` 落地至少 3 条真实确定性规则并接入 `.kapi/verify.toml` 全绿通过。
