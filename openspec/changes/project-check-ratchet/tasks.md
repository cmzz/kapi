# Tasks: Project Check Ratchet

## Phase 1: Schema、Review 与 Fixer 契约扩展
- [x] **T1.1** 扩展 `src/kapi/schema.py` 的 `REVIEW_SCHEMA`：按 OpenAI Structured Outputs 严格模式（全属性 `required`、关闭 `additionalProperties`、无 `oneOf`、nullable `enum` 显式含 `None`）新增 `check_proposal` 与 `skip_check_reason`。
- [x] **T1.2** 更新 `src/kapi/review.py`（`parse_review(..., strict_check_proposal=False)` 与 `merge_review_passes`）及 `src/kapi/pipeline.py`（新产出传 `strict_check_proposal=True`）：强校验 `check_proposal ^ skip_check_reason` 并保留历史向后兼容。
- [x] **T1.3** 更新 `src/kapi/fixer.py` 与 `src/kapi/templates.py` / `plugins/kapi/agents/kapi-coder.md`：将 `check_proposal` 渲染为 Fixer 硬性任务，RESULT 行新增可选 `checks_added` 与 `check_retire_ack` 字段支持。
- [x] **T1.4** 补齐 `tests/test_review.py`、`tests/test_schema.py`、`tests/test_fixer.py` 单测（含合法提案、非法双空、历史兼容、双 pass 合并）。

## Phase 2: Red-Before-Green 机械证伪器与 Manifest 引擎
- [x] **T2.1** 新增 `src/kapi/ratchet.py`：实现 `.kapi/checks/manifest.toml` 与 `sgconfig.yml` 的读写、文件锁保护、schema 校验与脚手架初始化（`init_checks_scaffold`）。
- [x] **T2.2** 在 `src/kapi/ratchet.py` 实现 `prove_check(repo_root, base_ref, head_ref, check_id, repeat=3)`：
  - 隔离 `git worktree add --detach` + 严格 `finally` 清理；
  - 校验叠入文件范围（仅允许 check 目录，严禁混入业务源码）；
  - 机械执行 Red-on-base（严格区分真实断言/规则命中与 `ImportError`/`SyntaxError`/collection error，支持新文件场景显式 `proof_mode="fixture_red"`）→ `sg test` 阳性/阴性对照 → Green-on-head（3 次零波动 + `budget_ms` 耗时护栏）；
  - 输出带文件 SHA-256 摘要与 `proof_mode` 的 `prove-receipt.json`。
- [x] **T2.3** 在 `src/kapi/ratchet.py` 实现 `promote_check`（文件锁 + 双文件原子替换与失败回滚，单调追加 `manifest.toml` 与 `.kapi/verify.toml` 的 `protect_paths`）、`run_checks`、`retire_check`、`audit_checks`，并与 `src/kapi/v3/verify_recipes.py` 深度联动（含 `sg` 缺失时 `infra_blocked=True` Fail-Closed）。
- [x] **T2.4** 新增 `tests/test_ratchet.py`：构造真实 git 临时仓库测试恒绿假 check 拦截、真 bug Red→Green 晋升、凭据 SHA-256 篡改拒绝、flaky check 拦截、超时与预算超限拦截、并发 promote 文件锁测试。

## Phase 3: Check-Tampering Gate v2（全层防语义弱化）
- [x] **T3.1** 新增 `src/kapi/check_tampering.py`：基于 `git diff --no-renames -z <base>..<head>` 确定性检出 5 类弱化信号（`check-file-deleted`、`check-severity-downgraded`、`check-ignore-expanded`、`check-manifest-tampered`、`verify-recipe-weakened`）。
- [x] **T3.2** 将 `check_tampering` 接入 `src/kapi/pipeline.py` 的 `implement/fix record` 装订门禁，支持显式 `check_retire_ack` 合法放行校验。
- [x] **T3.3** 新增 `tests/test_check_tampering.py`：覆盖全部 5 类弱化信号、行内豁免注释偷加、合法退役放行与 fail-closed 错误路径。

## Phase 4: CLI、Telemetry、Doctor 与 Kapi 自举试点
- [x] **T4.1** 在 `src/kapi/cli.py` 注册 `kapi checks {init,prove,promote,run,retire,audit}` 子命令族，并同步更新 `docs/cli.md`。
- [x] **T4.2** 在 `src/kapi/telemetry.py` 注册 `check.proposed` / `check.proven` / `check.promoted` / `check.retired` / `check.caught` 契约，并同步在 `tests/test_structural_invariants.py` 锁定。
- [x] **T4.3** 在 `src/kapi/doctor.py` 增加 `ast-grep`（`sg`）环境体检与安装提示。
- [x] **T4.4** **Kapi 自身首仓自举**：在当前 Kapi 仓库运行 `kapi checks init`，落地至少 3 条真实高价值确定性检查（例如：禁止 `src/kapi/` 内使用 `shell=True`、禁止裸 `git add -A`/`git add .`、禁止未注册的 telemetry emit），全部通过 Red-Before-Green 验真并接入 `.kapi/verify.toml` 全绿通过。
- [x] **T4.5** 运行全量测试 `uv run pytest -q` + `kapi checks run` + Buro × Codex 双审零 P0/P1 收口。
