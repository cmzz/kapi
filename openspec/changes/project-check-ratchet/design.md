# Design: Project Check Ratchet（项目级确定性检查自进化引擎）

## 1. 端到端系统架构

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  1. Review 阶段（高智商异源模型 · Token 重点投入区）                        │
│     Compliance Pass + Adversarial Pass -> merge_review_passes            │
│     每条 in_scope blocking finding 必含:                                  │
│       check_proposal { layer: L1|L2|L3|L4, rule_intent, red_repro, ... } │
│       或 skip_check_reason (受限枚举)                                      │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  2. Fix 阶段（kapi-coder / fixer）                                        │
│     在目标 Repo 内同时产出：                                               │
│       (a) 业务代码修复                                                     │
│       (b) 确定性 Check 产物（.kapi/checks/rules/*.yml 或 tests/invariants） │
│       (c) 若为 L2 规则，必带对应正反例 fixture（.kapi/checks/tests/）       │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  3. 机械验真闸门（0-Token · Kapi 确定性执行层）                            │
│     `kapi checks prove --base <base_sha> --head <fix_sha>`               │
│       ├─ 闸门 A: 隔离 worktree 切到 base_sha，仅覆写新增 check 文件        │
│       │          运行该 check -> 必须 RED (exit != 0)                     │
│       │          切到 fix_sha -> 运行该 check -> 必须 GREEN (exit == 0)   │
│       ├─ 闸门 B: 若为 L2(ast-grep)，运行 `sg test`（正反例全绿）            │
│       │          连续运行 N 次（默认 3）验证 0 flake + 耗时预算校验         │
│       └─ 产出带 SHA-256 的结构化 prove 证据（prove-receipt.json）          │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  4. 异源复审 + 自动入库锁定（守不变量 1：生成 ⊥ 验证）                      │
│     异源 Reviewer 复审业务修复 + Check 质量（查过拟合/升维机会/弱化）        │
│     blocking == 0 -> `kapi checks promote` 原子事务登记：                   │
│       ├─ 写入目标 Repo `.kapi/checks/manifest.toml`（id/layer/origin/sha） │
│       └─ 追加至 `.kapi/verify.toml` 的 `protect_paths`（派生 SHA-256 锁定） │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  5. 长期棘轮拦截（后续所有需求 · 0-Token 纯 CPU）                           │
│     - `verify_recipes` 全量跑 `.kapi/verify.toml`（含 L2 ast-grep & L3）   │
│     - `Check-Tampering v2` 拦截未授权删除/降级/加 ignore/改 manifest       │
│     - 合法退役/合并走 `kapi checks retire` + 异源审批                       │
└──────────────────────────────────────────────────────────────────────────┘
```

## 2. 核心模块详细设计

### 2.1 扩展 `REVIEW_SCHEMA` 与 `fixer.py`（Defect-to-Check 契约，兼容 OpenAI Structured Outputs 严格模式）
- **文件**：`src/kapi/schema.py`、`src/kapi/review.py`、`src/kapi/fixer.py`、`src/kapi/pipeline.py`
- **OpenAI Structured Outputs 严格模式对齐**：
  - `findings.items.required` 必须包含全部 properties（含新增的 `check_proposal` 与 `skip_check_reason`），所有嵌套对象必须设置 `"additionalProperties": False`，**严禁使用 `oneOf`**（OpenAI structured outputs 不在支持子集）。
  - `check_proposal` 采用 `anyOf: [{"type": "object", "additionalProperties": False, "required": ["layer", "engine", "rule_intent", "red_repro", "valid_control"], "properties": {...}}, {"type": "null"}]`：
    - `layer`: `enum ["L1", "L2", "L3", "L4"]`
    - `engine`: `enum ["typecheck", "ast-grep", "ruff", "eslint", "semgrep", "invariant-test", "regression-test"]`
    - `rule_intent` / `red_repro` / `valid_control`: `type: "string"`
  - `skip_check_reason` 采用 `{"type": ["string", "null"], "enum": ["one-off-typo", "external-service-behavior", "pure-aesthetic", None]}`（显式容纳 `null`）。
- **解析器互斥校验与历史兼容分流**：
  - `parse_review(review_json, *, strict_check_proposal: bool = False)`：
    - 读取历史归档 `review.json`（或未含新字段的旧数据）时默认 `strict_check_proposal=False`，保持向后兼容并将 `check_proposals_count` 记为 `0`；
    - `pipeline.py`（`kapi review run` 解析新产出时）显式传入 `strict_check_proposal=True`：对任意 `in_scope=true && severity in {"critical", "high"}` 的 finding，强校验 `bool(check_proposal) ^ bool(skip_check_reason)`（二者必须有且仅有一个非空），违者抛 `ValueError("missing_check_proposal_or_skip_reason")`。
  - `merge_review_passes` 必须保留每个 finding 的 `check_proposal` 与 `skip_check_reason` 字段并补齐双 pass 回归测试。
- `fixer.py` 渲染 blocking findings 片段时，将 `check_proposal` 显式渲染为 Fixer 的硬性交付任务，要求在 `RESULT` 中声明 `checks_added=<csv或->`。

### 2.2 目标仓库内 Check 目录与 Manifest 契约（守 `CLAUDE.md` 边界）
所有项目级 Check 资产**严禁写入 Kapi 源码**，统一落在目标项目仓库的标准目录：
```text
<target-repo>/
├── .kapi/
│   ├── verify.toml                 # 既有声明式验证入口，自动挂接 L2/L3/L4 组
│   └── checks/
│       ├── manifest.toml           # 棘轮台账：每条 check 的 id/layer/engine/files/origin/budget_ms/status
│       ├── sgconfig.yml            # ast-grep 项目配置（自动指向 rules/ 与 tests/）
│       ├── rules/
│       │   └── <check-id>.yml      # L2 ast-grep 规则（强制 severity: error）
│       └── tests/
│           └── <check-id>-test.yml # L2 ast-grep 正反例 fixture（valid >= 1, invalid >= 1）
└── tests/
    └── invariants/                 # L3 跨文件 AST / 契约结构不变量测试
```

`manifest.toml` 示例：
```toml
version = 1

[[checks]]
id = "no-bare-git-add-all"
layer = "L2"
engine = "ast-grep"
status = "active" # active | retired | superseded
files = [".kapi/checks/rules/no-bare-git-add-all.yml", ".kapi/checks/tests/no-bare-git-add-all-test.yml"]
command = ["sg", "scan", "-c", ".kapi/checks/sgconfig.yml", "--filter", "^no-bare-git-add-all$"]
test_command = ["sg", "test", "-c", ".kapi/checks/sgconfig.yml", "--filter", "^no-bare-git-add-all$"]
budget_ms = 200
origin_change = "git-ops-hygiene"
origin_finding = "F2"
proven_red_commit = "a1b2c3d4"
proven_green_commit = "e5f6g7h8"
```

### 2.3 Red-Before-Green 机械证伪器（`src/kapi/ratchet.py`）
这是消灭“Agent 自己写假绿 Check”的核心武器：
1. **输入**：`repo_root`、`base_ref`（修复前 commit）、`head_ref`（修复后 commit）、待验 `check_id` 及其新增/修改的 check 文件列表（`check_files`）。
2. **安全隔离**：使用 `git worktree add --detach <tmp_dir> <base_ref>` 创建只读语义临时目录（严禁污染用户当前工作树，finally 块强制 `git worktree remove --force` 清理）。
3. **只叠入 Check 文件（关键防作弊）**：从 `head_ref` 中仅提取 `check_files`（校验这些路径必须全部位于允许的 check 目录：`.kapi/checks/`、`tests/`、`scripts/check-*`，**严禁包含业务源码**），写入临时 `base_ref` worktree。
4. **阶段 1 — 修前必红（Red Proof，严格区分真实缺陷失败 vs 环境/导入/语法错误）**：
   - 支持两种显式证伪模式（写入 `prove-receipt.json` 的 `proof_mode` 字段，严禁混淆）：
     - **`proof_mode = "base_red"`（默认，适用于既有文件缺陷修复）**：在临时 `base_ref` worktree 运行 check 命令（`shell=False` + 严格超时）。
       - 若返回码 `== 0` → 直接判 FAIL（`reason="check-did-not-fail-on-base"`）；
       - 若为 `pytest`：使用 `--junitxml`（或结构化测试报告）做**正向失败类型验证**——目标用例必须进入 call 阶段并产生 `failure`（非 setup/teardown `error`），且异常类型必须为 `AssertionError`（或 check 显式声明的预期异常类型），严禁靠黑名单放过 `RuntimeError`/`TypeError`/`ImportError`/`SyntaxError`；非预期异常或退出码 `2/3/4/5` 一律判 FAIL（`reason="red_invalid_non_assertion_error"`）；
       - 若为 `ast-grep`：通过 `--json` 输出校验至少命中 1 条目标 `ruleId == check_id` 的违例才算合法 Red（配置错误/解析崩溃判 `red_invalid_engine_error`）；
       - 若缺少必需二进制（如未装 `sg`）→ Fail-Closed（`infra_blocked=True`）。
     - **`proof_mode = "fixture_red"`（仅当目标业务文件在 `base_ref` 尚不存在的新功能场景允许）**：要求 check 必须自带隔离的最小违例样本（`ast-grep` 的 `invalid` fixture 或独立负例测试），机械验证违例样本触发真实断言/规则命中失败，且 `head_ref` 全仓运行必绿。
5. **阶段 2 — 规则自检（Control Proof）**：若为 `ast-grep` 规则，解析测试 YAML 校验 `valid` 列表非空且 `invalid` 列表非空，运行 `sg test` 必须全绿。
6. **阶段 3 — 修后必绿 + 防波动 + 耗时预算（Green & Stability Proof）**：在 `head_ref` 隔离 worktree 连续执行 `repeat` 次（默认 3 次）：
   - 任意一次非 0 → FAIL（`reason="check-flaky-or-failed-on-head"`）；
   - 记录中位耗时 `median_ms`，超过 `budget_ms` → FAIL（`reason="check-budget-exceeded"`）。
7. **落盘不可篡改凭据**：输出 JSON 凭据（含 `base_sha`、`head_sha`、`check_files_sha256`、`red_exit_code`、`green_runs`、`median_ms`、`passed`）。

### 2.4 Check-Tampering Gate v2（全层防语义弱化）
现有 `src/kapi/test_tampering.py` 仅覆盖 Python pytest 的三类篡改。本设计新增 `src/kapi/check_tampering.py`，在 `kapi implement/fix record` 与 `oracle_adapter` 中作为硬门禁执行：
1. **受保护资产清单**：自动覆盖 `.kapi/checks/manifest.toml`、`.kapi/checks/sgconfig.yml`、`.kapi/checks/rules/**`、`.kapi/checks/tests/**` 以及 `.kapi/verify.toml` 中所有 `protect_paths`（由 `verify_recipes.py` 派生为 `VerifyConfig.protected_paths`）。
2. **确定性弱化信号检出（基于 `git diff --no-renames <base>..<head>`）**：
   - `check-file-deleted`：既有 active check 文件被删除；
   - `check-severity-downgraded`：`ast-grep`/`semgrep` 规则中 `severity` 从 `error` 改为 `warning`/`info`/`hint`/`off`；
   - `check-ignore-expanded`：规则文件或 `sgconfig.yml` 中 `ignores`/`files`/`paths` 过滤条件缩小了扫描范围，或业务代码中新增未申报的 `ast-grep-ignore` / `noqa` / `eslint-disable` 行内豁免注释；
   - `check-manifest-tampered`：未经 `retire` 协议擅自将 `status = "active"` 改为 `retired` 或调大 `budget_ms`；
   - `verify-recipe-weakened`：`.kapi/verify.toml` 中将 `required = true` 改为 `false` 或移除既有的 `protect_paths` 项。
3. **合法晋升与退役事务边界（防自锁死锁）**：
   - **单调追加放行与崩溃恢复（Promote Journal）**：`Check-Tampering v2` 明确区分“破坏性修改既有条目”与“单调追加新 Check”。为解决双文件 `os.replace` 在进程崩溃时的半写不一致，`kapi checks promote` 采用**写前日志（WAL）协议**：持 `manifest.toml` 文件锁 → ① 校验 `prove-receipt.json` 文件 SHA-256 与异源 review `blocking==0`；② 将两份文件的旧快照与目标内容写入 `.kapi/checks/.promote.journal.json`（fsync）；③ 依次通过临时文件 + `os.replace` 单调追加更新 `.kapi/checks/manifest.toml` 与 `.kapi/verify.toml` 的 `protect_paths`；④ 调用 `verify_recipes.load_verify_config` 校验合法性，通过后删除 journal（校验失败则按 journal 快照回滚）。任意后续 `kapi checks {promote,run,doctor}` 入口若检测到残留 journal，自动按快照执行幂等回滚恢复。
   - **显式退役放行（Retire）**：仅当附带合法 `check_retire_ack`（含 `check_id`、`reason`、`superseded_by` 或 `spec_change_ref`）且经**异源 Reviewer** 批准时，才允许变更既有 active check。

### 2.5 CLI 子命令族（`kapi checks`）
严格遵循 `CLAUDE.md`“跨项目通用原子操作”边界，新增 `kapi checks` 子命令组：
- `kapi checks init`：在目标仓库脚手架化 `.kapi/checks/`（`manifest.toml`、`sgconfig.yml`）并将 `ast-grep` / `invariants` 分组挂接到 `.kapi/verify.toml`（含 `requires_bin` Fail-Closed 检测）。
- `kapi checks prove --base <ref> --head <ref> --id <check_id>`：执行 Red-Before-Green + 阳性对照 + 零波动 + 耗时预算机械验证，输出结构化 JSON 凭据。
- `kapi checks promote --id <check_id> --prove-receipt <path>`：校验凭据有效性与异源 review `blocking==0` 后，按原子事务单调追加至 `manifest.toml` 与 `.kapi/verify.toml` 的 `protect_paths`（失败自动回滚）。
- `kapi checks run [--layer L2|L3|L4] [--id <check_id>]`：本地 0-Token 批量运行全部 active checks 并输出每条耗时与拦截统计。
- `kapi checks retire --id <check_id> --reason <text> [--superseded-by <new_id>]`：显式合并/升级/退役旧规则，生成结构化退役声明并归档（不物理删除历史记录）。
- `kapi checks audit`：扫描棘轮健康度（列出耗时 Top-N、长期 0 命中但高耗时的候选优化项、以及跨 run 高频 `medium` advisory 的待晋升建议）。

### 2.6 与现有 Kapi 流水线与 Telemetry 的深度集成
- **Telemetry 指标**：在 `src/kapi/telemetry.py` 新增 `EMIT_FIELD_CONTRACT` 契约事件：
  - `check.proposed`（来自 Review 阶段，记录 layer/engine/category）
  - `check.proven`（记录 red_exit/green_runs/median_ms/passed）
  - `check.promoted` / `check.retired`
  - `check.caught`（后续 run 在 `verify` 阶段被既有棘轮拦截时上报，直接量化“防复发收益”！）
- **同步扩展 `tests/test_structural_invariants.py`**：确保新增的 telemetry kind 与 `RESULT` 新键自动纳入 Kapi 自身的结构不变量测试。
- **Prompt 模板与 Agent 契约**：更新 `plugins/kapi/agents/kapi-coder.md` 与 `src/kapi/templates.py`，明确 Fixer 必须按 `check_proposal` 产出确定性 Check 并通过 `kapi checks prove`。

## 3. 风险与边界兜底

1. **`ast-grep`（`sg`）未安装时的 Fail-Closed 策略**：若目标仓库 `.kapi/checks/manifest.toml` 中存在 active 的 `ast-grep` 规则，但运行环境缺少 `sg` 二进制，必须按 `verify_recipes.py` 的既定原则返回 `infra_blocked=True`，**严禁静默跳过**；`kapi doctor` 同步增加 `sg` 可用性检测与安装提示。
2. **行内豁免注释滥用（`ast-grep-ignore` / `noqa`）**：`Check-Tampering v2` 对业务 diff 中新增的行内豁免注释做正则扫描，未在 `check_retire_ack` 中声明理由的一律阻断，防止 Agent 用注释架空静态规则。
3. **跨平台与并发安全**：`kapi checks prove` 使用独立临时目录的 `git worktree` 并带唯一后缀与 `atexit`/`finally` 清理；`manifest.toml` 写入复用 `state.py` 的文件锁机制，防止并行 change 同时 promote 产生写冲突。
