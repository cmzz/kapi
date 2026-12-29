<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi v3.6

**零信任验证、收敛与分支全生命周期内核 —— 证据完整性（裁决器 v2 + 类型化测试收据 + 默认 Diff 密钥门禁 + 统一 SARIF/JSON 扫描器桥）、工具 × 模型跨厂商自由正交、受控 E3 实证探针、可选 Diff 变异测试 → 棘轮加固、语义影响图与 36 例 `kapi bench verify` 校准基准。**

Kapi 是面向 AI 编程 Agent 的开源 **零信任 Meta-Harness 与验证收敛内核**。内层编码完全放权给原生客户端（**Claude Code、Antigravity、Codex、Cursor、Orca、T3Code、MiniMax Code**），外层打通全生命周期闭环：**工具 × 模型正交路由**（仅需 **AGY + Codex 2 套订阅** 即可通过 `--review agy-claude` / `--review-model` 跑满 Google ⊥ OpenAI ⊥ Anthropic 三大异源 Tier-B 终审面板，同时保留 MiMo/DeepSeek/mcode 等廉价牛马专职搬砖、严禁进终审）、**Ratchet 晋升基线保留 + 类型化测试收据**（彻底击杀 0 执行/全跳过/空壳断言假绿测试）、**裁决器 v2 + 零明文泄露 Diff 密钥门禁 + 纯标准库 SARIF 2.1.0 / Gitleaks / ast-grep / Squawk / Semgrep / golangci-lint 统一证据桥**、**受控 E3 探针 + 可选 `--mutate` / `kapi checks harden` Diff 变异测试直通棘轮**、**Python AST / SCIP 语义影响图**，以及 **36 例离线校准基准 `kapi bench verify`**。

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/cmzz/kapi/releases/tag/v3.6.1"><img src="https://img.shields.io/badge/version-3.6.1-2563eb" alt="Version"></a>
  <a href="#v30-零信任验证与收敛内核五大支柱"><img src="https://img.shields.io/badge/验证内核-E0--E4%20异构面板-dc2626" alt="E0-E4 异构面板"></a>
  <a href="#kapi-如何与-claude-codeantigravitycodex-等-agent-协作"><img src="https://img.shields.io/badge/一等原生客户端-7%20大接入-0ea5e9" alt="7 大原生客户端"></a>
  <a href="#双模式执行宿主原生并发-ui--247-联邦控制面"><img src="https://img.shields.io/badge/Always--On-0%20外部依赖-0f766e" alt="0 外部依赖"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#v36-验证内核全面升级证据完整性工具--模型正交e3-探针变异测试与-36-例校准基准">v3.6 验证内核</a> &nbsp;&nbsp;
  <a href="#v32--v33-分支全生命周期与-diff-触发-sqlorm-审稿包">v3.2–v3.3 生命周期与 SQL</a> &nbsp;&nbsp;
  <a href="#kapi-如何与-claude-codeantigravitycodex-等-agent-协作">协作分工与 1+1&gt;2</a> &nbsp;&nbsp;
  <a href="#v20-架构大变革核心瘦身与-meta-harness-升级">v2.0 架构瘦身</a> &nbsp;&nbsp;
  <a href="#60-秒零密钥体验">60 秒演示</a> &nbsp;&nbsp;
  <a href="#双模式执行宿主原生并发-ui--247-联邦控制面">双模式与决策中心</a> &nbsp;&nbsp;
  <a href="README.md">English</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi v2.0 Meta-Harness 架构：外层工程质量控制面包裹内层原生编程客户端" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>Meta-Harness，绝不重复造 Agent</b><br>
      <sub>彻底清除内置编码循环，原生接入 Claude Code、Antigravity（AGY）、Codex、Cursor、Orca、T3Code 与 MiniMax Code（<code>mcode</code>）。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>原生并发 UI × 零信任裁判</b><br>
      <sub>通过 <code>kapi task</code> 驱动宿主原生并行子 Agent 卡片，底层由 SHA 锁保护路径、干净检出 Oracle 与串行 Merge Queue 兜底。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>联邦决策中心 &amp; T1 控制面</b><br>
      <sub>统一 <code>kapi hub</code> / <code>kapi inbox</code> 汇聚多机与多宿主审批，支持单任务局部阻断、<code>&lt;= 500</code> Token <code>kapi goal constrain</code> 与 5 工具 <code>kapi mcp</code>。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>永久瘦身 42% + 0-Token 棘轮</b><br>
      <sub>源码从 <code>101.7k</code> 精简至 <code>58.9k</code> LOC（<code>R-KAPI-4</code> 永久锁死），内置 7 大三仓验证模式、<code>kapi checks</code> 与 <code>kapi bench</code>。</sub>
    </td>
  </tr>
</table>

</div>

---

## Kapi 如何与 Claude Code、Antigravity、Codex 等 Agent 协作

**Claude Code、Antigravity（AGY）、Codex、Cursor、Orca、T3Code、MiniMax Code** 这些客户端每周都在疯狂进化内层编码能力——代码搜索、LSP、精准编辑、Shell 调试、上下文压缩与原生子 Agent 交互。在编排器里重复造这些内层轮子注定越做越重、越做越慢。

**Kapi v2.0 做了一次彻底的架构切割**：永久删除历史单终端编码循环，向上退一层，成为站在所有编程客户端之上的**外层工程质量与持久交付控制面（Meta-Harness）**。

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 外层 · Kapi v2.0 Meta-Harness（工程质量、状态真源与人类决策平面）           │
│                                                                            │
│  1. 写前契约闸门   /kapi-spec 盲评规格 · from-spec DAG · SHA 锁保护路径    │
│  2. 隔离与韧性     Git Worktree · $KAPI_SCRATCH_DIR · 单任务局部阻断       │
│                    9 字段 Warm Retry · 配额自动停泊 · <=500t 约束账本      │
│  3. 零信任裁判     干净检出独立 Oracle · 跨厂商异源复审 · 串行 Merge Queue │
│  4. 统一控制面     SQLite 真源 · kapi hub/inbox · 5 工具 MCP · 检查棘轮    │
└───────────────────────────────┬──────────────────────────▲─────────────────┘
       签出 worktree + Prompt   │                          │ 封印候选提交
       或原生协议异步派发       │                          │ （先销毁 scratch）
┌───────────────────────────────▼──────────────────────────┴─────────────────┐
│ 内层 · 各原生编程客户端（编码速度、创造力与原生交互体验）                   │
│                                                                            │
│  Claude Code · Antigravity (AGY) · Codex · Cursor · Orca · T3Code · mcode  │
│  代码搜索/LSP · 文件编辑重构 · Shell 调试 · 上下文压缩 · 原生并发 Swarm UI │
└────────────────────────────────────────────────────────────────────────────┘
```

### 清晰的职责边界（各自管什么）

| 职责领域 | 原生编程客户端（Claude Code / AGY / Codex / Orca / mcode） | Kapi v2.0 Meta-Harness |
| --- | --- | --- |
| **读代码、改代码、跑调试** | **100% 负责**（原生文件编辑、LSP、Shell、上下文压缩与推理） | 绝不碰业务源码，永久移除内置编码工具循环 |
| **前台多路并发与交互 UI** | **100% 负责**（AGY 原生子 Agent/Swarm 卡片、Claude Agent Teams、Codex subagents、Orca 工作台） | 走 `kapi task` 控制反转时，绝不把并发吞进黑盒后台命令 |
| **临时脚手架与验证创造力** | **自由发挥**：在仓库外 `$KAPI_SCRATCH_DIR` 内现写临时代理、E2E 探针或复现脚本 | 提供隔离 `$KAPI_SCRATCH_DIR` 并在验收前 Fail-Closed 彻底销毁 |
| **需求契约与防偷懒红线** | 在盲评契约下起草 OpenSpec（`/kapi-spec`） | 强校验 `openspec validate --strict`、SHA 锁死 `protected_paths`、拦截删弱测试 |
| **独立验收与无冲突合入** | 绝不自己批自己的代码 | 干净检出独立 Oracle + 跨厂商异源只读复审 + 串行 rebase/CAS Merge Queue |
| **跨重启、跨会话与长程韧性** | 单会话上下文易衰减、关窗即断 | SQLite WAL 唯一状态真源、断点续传、单任务局部阻断、Warm Retry 与账号配额停泊 |
| **人工审批与长期工程免疫** | 分散在各个终端/标签页里反复切窗确认 | `kapi hub` / `kapi inbox` 跨宿主统一审批 + `kapi checks` 0-Token 永久机械防线 |

### 四种实战配合方式

1. **配合方式 A · 全生命周期零信任快车道（`kapi pulse` → `kapi start` → `kapi gate` → `kapi land`，适合 `< 30 min` 日常需求，零跨会话失忆、零孤儿 worktree）**
   开干前 0-Token 看清全部 sibling worktree 与未合入分支、自动拉最新上游基线开工、热会话满速写完后一步零信任验收、验收通过后一键合入并清理 worktree 与分支：
   ```bash
   kapi pulse --format markdown                                 # 0-Token 态势卡：基线落后数、全部 worktree、未合并分支与近期 Gate 回执
   kapi start feat/my-feature                                   # fetch + --ff-only 更新基线 + 创建隔离 sibling worktree
   kapi gate --auto-deps --review codex --author-vendor google  # 干净检出 Oracle + 防篡改 + 跨厂商异构审稿
   kapi land                                                    # 验明全区间最新 Gate 回执 → 同步基线 → 安全合入 → 清理 worktree 与分支（需推远端才加 --push）
   ```
   脏/分叉基线、缩窄 `--base` 或被新失败覆盖的旧回执、残留合并状态、含 `.env` 等被忽略用户文件的 worktree、合并冲突全部 Fail-Closed 保护，绝不静默丢代码或自动 push。
2. **配合方式 B · 控制反转（`kapi task`，适合 Antigravity / Claude Code / Codex 会话内多路并行）**
   用 `kapi goal from-spec --change <id> --batch-by-section --auto-deps --yes` 将同章节紧耦合步骤合并为热会话大任务，并利用两级分层 Oracle（`tier = "stage"` vs `tier = "final"`）跳过中间提交的重型 E2E：
   - `kapi task next`：查看当前 DAG 就绪且写范围不相交的任务；
   - `kapi task checkout --host agy`：Kapi 原子签出隔离 Git Worktree + `$KAPI_SCRATCH_DIR` + 只读 `.kapi-spec/` 并给出薄 Prompt；
   - 宿主用**自己的原生并发工具**（AGY `invoke_subagent`/Swarm、Claude Code Agent Teams、Codex subagents）拉起原生可见的多路并发子 Agent 卡片写代码；
   - `kapi task submit`：自动销毁 scratch、在全新干净检出跑独立 Oracle + 跨厂商异源复审 + 串行 Merge Queue 晋升。
3. **配合方式 C · 外层驱动内层（`kapi daemon` / `--runtime orca` / `kapi serve`，适合过夜、合盖、Mac Mini 与异构混编）**
   当你要合盖睡觉或跨厂商混编（例如 Codex 写后端 + Claude 审架构 + `mcode` 跑测试）时，Kapi 通过 `src/kapi/v3/providers/` 的一等适配器原生驱动各客户端（复用 `--resume`、`--effort`、`--json-schema`、ACP、App-Server、Orca CLI）：单任务遇歧义仅局部阻断、兄弟分支照常推进；撞账号配额上限自动停泊等 `resetAt`；人类审批集中推到 `kapi hub` 或手机端（`ntfy`/飞书/Webhook）。
4. **配合方式 D · 跨宿主无缝接力（同一份 SQLite 状态真源）**
   早上在 Claude Code 里跑 `/kapi-spec` 定好契约 → 中午切到 Antigravity 里通过 `kapi task` 4 路原生并发开写 → 晚上合盖前交由 Mac Mini（`kapi node`）或 Orca 跑完收口，全程共用同一份 SQLite 目标库、`kapi goal constrain` 约束账本与验收回执。

### 真的能做到 `1 + 1 > 2` 吗？（实事求是的适用边界）

| 使用场景 | 实际效果 | 原因说明 |
| --- | :---: | --- |
| **中大型功能、多文件/多仓重构、多路并行开发、强质量红线或无人值守过夜交付** | **显著 `1 + 1 > 2`** | 既完整吃到 Claude/AGY/Codex 原生编码速度与 UI，又叠加了它们天生缺失的「零信任独立验收、隔离并行无冲突合入、跨厂商抓真 Bug、抗重启续跑、统一决策中心与 0-Token 永久防回归」。 |
| **5 分钟一次性小脚本、单文件改文案、纯主观探索性草图** | **直接裸用原客户端更快** | 没有合入冲突风险或可自动化验收契约时，隔离 Worktree + 干净检出 Oracle 反而是额外摩擦。 |

---

## v3.6 验证内核全面升级：证据完整性、工具 × 模型正交、E3 探针、变异测试与 36 例校准基准

**Kapi v3.4 → v3.6** 全面加固零信任验证内核，同时死守轻量红线——核心运行时依赖依然只有 Python 3.11+ 与 `jsonschema>=4.0`：

### 1. 工具 × 模型跨厂商自由正交 —— 2 套订阅即可跑满 3 大顶级上游
- 内置 `agy-claude` Profile（走 `agy` CLI 调 `claude-opus-5-5-high`，规范上游归属 `anthropic`），`kapi gate` 新增支持任意自定义只读 `--review <profile>` 与 `--review-model <model>`。
- 多模型宿主 CLI（`agy`、`cursor`、`opencode`）允许在同一个工具内调用真正正交的上游模型家族（`google ⊥ anthropic`）互审；同时**严格拦截**同上游版本号互审（如 `codex 6.3` vs `6.2`）、单厂商 CLI 伪造跨厂商模型名（如 `codex --review-model claude-*`）以及未钉死上游的 `auto` 模型。
- `mimo`、`deepseek`、`qwen`、`glm`、`kimi`、`mcode`、`ollama` 等 10+ 廉价/本地牛马 Profile 100% 保留供 `--worker` 批量搬砖，并继续严禁进入只读终审。

| 写码主力 | Kapi Tier-B 双异源终审面板 | 覆盖独立上游厂商 | 最少订阅数 |
| --- | --- | --- | --- |
| **AGY**（`gemini-4-neon-high`，`google`） | **Codex**（`openai`）+ **`agy-claude`**（`anthropic`） | `google` ⊥ `openai` ⊥ `anthropic` | **仅 2 套**（AGY + Codex） |
| **Codex**（`gpt-6.3-astra`，`openai`） | **AGY**（`google`）+ **`agy-claude`**（`anthropic`） | `openai` ⊥ `google` ⊥ `anthropic` | **仅 2 套**（AGY + Codex） |
| **MiMo / DeepSeek / `mcode`**（`--worker`） | **Codex**（`openai`）+ **Claude / `agy-claude`**（`anthropic`） | 廉价搬砖 ⊥ 双顶级终审 | 1–2 套 + 廉价 API |

### 2. 证据完整性（`v3.4`）—— 击杀假绿测试、裁决器 v2 与统一扫描器证据桥
- **Ratchet 晋升基线保留**：当 `.kapi/verify.toml` 仅包含 Ratchet 晋升检查时，`kapi gate`、`oracle_adapter` 与 `from-spec` 自动组合保留 `.kapi/config.toml` 或自动探测的主测试套件（如需显式覆盖可配 `replace_baseline = true`）。
- **类型化测试执行收据（`test_evidence.py`）**：纯标准库解析 JUnit XML、`go test -json`、Jest/Vitest JSON 及 `pytest`/`go test`/`cargo test`/`unittest` 摘要，对“退出码 0 但 0 执行 / 全跳过 / Go `[no tests to run]`”假绿一律 `oracle_zero_tests_executed` 阻断；`uncovered_changed_tests` 默认 Fail-Closed（可配 `allow_uncovered_changed_tests = true` 显式豁免）。
- **防篡改加固**：新增拦截空壳新测试（`pass`、`assert True`）、断言常量弱化以及 Rust `*_test.rs` / `tests/*.rs` 防篡改，且绝不误伤靠异常校验的合法单测（如 `subprocess.run(..., check=True)`、`raise_for_status()`、`jsonschema.validate()`）。
- **裁决器 v2**：严格分离 Relevance（改动文件/符号区间相关性）与 `E2` 独立佐证，根除同文件无关行、低级别邻近评论、同厂商双 lens 与低级别 lint 虚升 `E2`；`--review off` 时跳过无用 `build_impact_map()` 提速快路径。
- **默认 Diff 密钥门禁 + 统一 SARIF 2.1.0 / JSON 扫描器桥（`scanner_evidence.py`）**：默认开启零明文泄露 Diff 密钥扫描（本机装有 `gitleaks` 时叠加调用，无则标准库高置信规则兜底，落盘/进 Prompt 前强制脱敏，明文泄露为 `0`）；可在 `base_sha` 冻结的 `.kapi/verify.toml` 按需声明 `gitleaks`、`ast-grep`、`squawk`、`semgrep`、`golangci-lint` 或 CI `sarif-file`（严格 Diff 过滤防历史债务噪音，静态证据封顶 `E2`）：

```toml
# 在 base_sha 冻结的 .kapi/verify.toml 中按需声明确定性扫描器
[[scanner]]
tool = "squawk"
required = false          # 缺二进制时标记 skipped_missing_binary（设为 true 则 infra_blocked）

[[scanner]]
tool = "ast-grep"
config = "sgconfig.yml"
blocking_severities = ["critical", "high"]
```

### 3. 受控 E3 实证探针与 Diff 级变异测试深水通道（`v3.5`）
- **受控 E3 探针加固与接线（`verification_runtime.py`、`review_panel.py`）**：裸 `rc == 0` 默认返回 `INCONCLUSIVE`（绝不洗白 `critical` 缺陷），任何探针篡改 checkout 即使超时或报 `OSError` 也 Fail-Closed 拦截；开启 `--empirical` 后，Tier-B 面板自动对未获佐证的争议 `high` 项运行最多 2 次受信任测试探针，真实复现失败即晋升 `E3`。
- **可选 Diff 级变异测试 → 棘轮加固（`mutation.py`、`kapi checks harden`）**：绝不拖慢默认日常 `kapi gate`。显式运行 `kapi gate --mutate sampled|full` 或 `kapi checks harden` 即可调用内置零依赖 Python AST Diff 采样变异器（隔离 worktree + `PYTHONDONTWRITEBYTECODE=1` 防 `.pyc` 污染 + 软链防护），并原生适配 `cargo-mutants --in-diff` 与 `gremlins`，直接把存活变异体转化为 `regression-test` Ratchet 加固草稿。

### 4. 语义影响图与 36 例离线校准基准（`v3.6`）
- **语义影响图升级（`impact_map.py`）**：Python AST 精确 `end_line`、同文件调用追踪、import/alias 校验、JS/TS/Go/Rust 花括号匹配区间、可选 `.kapi/scip.json` 索引消费，以及多仓模式完整合并符号/调用/兄弟/隐患图。
- **36 例离线验证校准套件（`kapi bench verify`）**：100% 离线纯标准库运行（即使在无 `pytest` 的独立 `uv tool install` 环境也能 4 秒跑完），输出 Precision / Recall / F1 / 假绿率（`0.0`）/ 密钥明文泄露数（`0`）与真实暖门禁 `p50`/`p95` 延迟。

```bash
# 仅需 AGY + Codex 两套订阅跑满 3 上游异源面板（AGY Gemini 写码 -> Codex + AGY Claude 联审）
kapi gate --review codex --panel heterogeneous --author-vendor google

# 显式指定工具 × 模型组合审查 + 受控 E3 实证探针
kapi gate --review agy --review-model claude-sonnet-5-5-high --empirical --author-vendor openai

# 深水区 Diff 级变异测试 -> 自动产出 Ratchet 回归加固草稿
kapi gate --mutate sampled --mutant-budget 12
kapi checks harden --base main --mutant-budget 12

# 4 秒离线跑完 36 例验证内核校准基准
kapi bench verify
```

---

## v3.2 & v3.3 分支全生命周期与 Diff 触发 SQL/ORM 审稿包

- **`v3.2.0` 全生命周期与 0-Token 跨 Worktree 态势感知**：
  - `kapi pulse --format markdown` / MCP `kapi_project_pulse`：0 Token 一次看清远端新鲜度、全部 sibling worktree、未合并分支、活跃 OpenSpec 与近期 Gate 回执。
  - `kapi start <branch>`（先 `fetch + --ff-only` 拉最新基线再开干净 worktree）、`kapi land`（验收后同步基线、安全合并、清理临时 worktree 与已合并分支，绝不私自 `--push`）、`from-spec --sync-base` 与 `gate` `base_behind_remote` 提示。
- **`v3.3.0` Diff 触发领域审稿包与防篡改仓库审查清单**：
  - 0-Token 持久化/DDL/读写兄弟与 ORM 单测雷达（`domain_signals.py`），非 SQL 仓 0 额外 Token 税。
  - 内置 Diff 触发式审稿包（`read-write-parity`、`sql-rdbms`、`orm-tx-test`）+ 严格从 `base_sha` 冻结加载的 `.kapi/review-focus.md` 与加固 `--focus-file`。
  - `kapi spec` 原生支持 `agy`、`cursor`、`t3` 写手路由。

---

## v3.1 日常主力极速与 Agent 体验升级

基于本仓自举复盘，**Kapi v3.1.0** 打通热会话高频使用的最后 4 处摩擦：

- **Oracle 与跨厂商审稿默认双路并行（墙钟耗时砍半）**：`kapi gate --review codex` 同时在独立检出树起跑全量 Oracle 与 OS-readonly 跨厂商审稿，一趟返回全部测试失败与 P0/P1 审稿缺陷（`--sequential-review` 可回退串行省 Token）。
- **人类 / Agent 直读 Markdown 报告（`--format markdown`）**：`kapi gate` 与 `kapi converge` 均支持输出清晰可读的 Markdown 表格、攻击面摘要与 `E0–E4` 缺陷清单（默认仍保持机器可读单行 JSON）。
- **定向快审模式（`--review-only` + `--focus` / `--focus-file`）**：即使仓库尚未配置 `.kapi/verify.toml`，也能直接带自定义核验清单跑防篡改 + `impact_map` + 跨厂商只读审稿——永久标记 `review_only=true, merge_eligible=false`。
- **零胶水内置修复预设（`kapi converge --fixer codex|claude|agy`）**：无需手写 `--fixer-cmd` 胶水脚本，一条命令在独立分支完成有界收敛，并在第 0 轮前 Fail-Fast 阻断修复者与审稿者同源自审。
- **`v3.1.1` 实战复盘收敛与诊断加固**：
  - **同文件整改收敛刹车（根治 5–8 轮单文件打地鼠）**：按 `git diff --inter-hunk-context=0` 精确投影历史阻断行号，始终强阻断 `critical`、`security`、`contract-break`、`missing-requirement`、调用方回归、本轮改动内回归及未触碰旧锚点，对多轮整改后同文件反复延伸的推测性边角自动降级为 `same_file_untouched_hunk_deferred` / `convergence_cap_deferred`。
  - **安全 POSIX 前置 `KEY=VAL` 环境变量解析**：全链路支持 `PYTHONPATH=backend pytest ...`（覆盖 `verify_recipes`、`gate`、`ratchet` 与测试覆盖率识别），同时强拦截 `LD_*` / `DYLD_*` / `PATH` / `NODE_OPTIONS` / `KAPI_*` 与越界 `PYTHONPATH`。
  - **干净 `dep_cache` 报错提取、原子空目标去重与 Inbox/遥测补齐**：合并 `stdout+stderr`、过滤 Node `DeprecationWarning` 并逐行脱敏；`from-spec` 事务级原子回收未启动重复空 Goal；`kapi inbox` 直出终审阻断清单，`gate_sessions.db` 与 `events.ndjson`（`gate.run`）全量沉淀耗时与收敛指标。
- **`v3.1.2` 审稿瞬态自愈、纯只读 Inbox 与智能面板默认开启**：
  - **审稿引擎瞬态自愈与精准记账**：在单一共享超时预算内对瞬态断网/路由故障自动短退避重试 1 次（绝不把 300s 硬超时翻倍，daemon 侧维持单次预算隔离 `max_transient_retries=0`），剥离 `ClaudeEngine` Prompt 回显与 `item.*` JSONL 噪声，全局脱敏 URL 通用基础认证密码，准确落盘 `infra_blocked` 与真实 `review_duration_ms`，并禁止 `kapi converge` 在基础设施/审稿异常时误派发写码修复器。
  - **纯只读 `kapi inbox`（`mode=ro`）**：不再刷写历史 `kapi-v3.db` 时间戳，安全兼容 `0o555` 只读目录与缺 `checkpoints` 表的历史库，并在 `node_health` 显式汇报不可读库告警。
  - **智能默认 `--panel auto`**：CLI `kapi gate`/`kapi converge` 与 MCP `kapi_gate_run` 只要开启 `--review`，默认启用 `--panel auto`（中低风险零额外开销，高风险改动自动触发异构合议；显式传 `--panel off` 可关闭）。

```bash
# Oracle + 异构面板双路并行 + Markdown 直读报告
kapi gate --review codex --panel auto --format markdown --author-vendor google

# 脏工作区定向快审（不跑重型单测，永久 merge_eligible=false）
kapi gate --preflight --review-only --review codex --focus "重点检查 fail-closed 与租户隔离" --format markdown

# 一条命令内置 Claude 修复 + Codex 复审有界收敛
kapi converge --fixer claude --review codex --panel auto --max-rounds 2 --format markdown
```

---

## v3.0 零信任验证与收敛内核（五大支柱）

**Kapi v3.0.0** 完整落地五大结构性支柱，让 `kapi gate` / `kapi converge` 从工程真值、实证证据、跨模型异构审查到长期复利全面超越手工 `Orca + Buro` / `AGY + Codex`（零新增运行时依赖、`DDL_31` 零破坏）：

1. **支柱一 · 0-Token 攻击面调用图、轻量意图包与全语言防篡改对齐（`impact_map.py`、`intent.py`、`gate.py`）**：
   - 在任何 LLM 花掉第一个 Token 前，亚秒级通过 Python AST + 有界 `git grep` 算出 `changed_symbols`、1 跳 `caller_files`、`sibling_implementations` 与 `fail_open_hazards`，同步喂给审稿 Prompt 与调用方感知整改范围（`remediation_caller_files`），杜绝改签名改坏未触及调用方被漏放。
   - 支持 `--intent` / `--intent-file` / `--spec`（严格从受信任 `base_sha` 读取，防止候选提交提示词注入），并与非信任 commit 上下文硬隔离。
   - 补齐多语言 `auto-changed-tests`（Python `pytest` / JS·TS `vitest`·`jest` / Go `go test`）、JS/TS & Go 删弱/跳过测试拦截（含 `.only`/`.skip`/`t.Skip`）、`check_tampering`（`# noqa`/`eslint-disable`/manifest 弱化）、跑后 `HEAD` 不可变校验与如实区分已执行/已跳过的 `coverage_receipt`。
2. **支柱二 · 共享只读 L2 实证运行时与 `E0–E4` 证据裁决器（`verification_runtime.py`、`adjudicator.py`）**：
   - `--empirical` 为只读审稿沙箱挂载只读 `.venv` `PYTHONPATH` 与 `node_modules` `NODE_PATH`（清洗密钥并隔离 `$HOME`），支持白名单受控复现探针 `run_controlled_probe`（严格区分真实断言复现 `CONFIRMED/E3`、反证 `REFUTED` 与环境依赖错误 `INCONCLUSIVE`）。
   - `E0–E4` 裁决器终结多模型简单取并集误杀风暴：探针 `REFUTED` 可直接否决模型误报；两家不同厂商模型在同文件 ±5 行内独立锚定同一缺陷即便措辞不同也达成 `E2` 共识；无佐证的单模型 `E1` `high` 自动降级为待复核，而有锚点的 `critical` 永远阻断。
3. **支柱三 · 跨提交有状态 Gate 会话、零污染 `--preflight`、按需 `kapi mcp --gate` 与显式 `kapi converge`（`gate_session.py`、`convergence.py`）**：
   - 仓外 `~/.kapi/gate_sessions.db` 按 Git 血缘追踪跨提交 finding 谱系（绝不污染目标仓 `git status`，只读查询严格 `?mode=ro`），连续跑 `kapi gate` 自动开启整改感知增量复审。
   - `kapi gate --preflight` 基于隔离临时索引快照校验脏工作区（不碰 `.git/index` 与工作区），永久标死 `merge_eligible=false`。
   - `kapi mcp --gate` 按需暴露 `kapi_gate_run`（禁止传入任意 `test_cmd`）与 `kapi_gate_status`，同时保持默认 `kapi mcp` 严格 5 工具低上下文税。
   - `kapi converge --fixer-cmd "..." --max-rounds 2` 在独立隔离分支/worktree 中执行显式有界「验证 → 修复 → 复证」收敛闭环，绝不自动合入或污染当前分支。
4. **支柱四 · 缺陷自动棘轮化复利飞轮（`ratchet.py`、`kapi checks draft`）**：
   - `kapi gate` 自动从受信任 `base_sha` 挂载并执行 `.kapi/checks/manifest.toml` 中所有 active 棘轮检查，并锁定 `.kapi/checks/sgconfig.yml`。
   - `kapi checks draft` 可直接基于 Gate 会话抓到的 `(rejected_sha, fixed_sha)` 血缘一键起草 Red-Before-Green 不变量测试或 `ast-grep` 规则+对照用例；`promote_check` 全面锁死 verdict、零阻断/升级、不可变性与 `>= 12` 位 commit 绑定。
5. **支柱五 · 风险分级跨模型异构审查面板与 `AgyEngine` 一等只读审稿（`review_panel.py`、`engines.py`）**：
   - 新增 `AgyEngine`（`agy --mode plan --sandbox --json-schema --print`），与 `CodexEngine`、`ClaudeEngine` 共同构成 `openai` / `anthropic` / `google` 三厂商正交审稿矩阵。
   - `kapi gate --review codex --panel auto` 在中低风险改动保持单审极速，命中高风险面自动升级为两家真正正交的底层模型家族并行复审（`--panel heterogeneous` 强制双厂商 Fail-Closed）。

```bash
# 一键零信任验证：0-Token 攻击面图谱 + 高风险自动升级双厂商异构面板 + L2 实证沙箱
kapi gate --review codex --panel auto --empirical --author-vendor google

# 未提交草稿的零污染预检（不改工作区/索引，永久标记 merge_eligible=false）
kapi gate --preflight --review codex

# 独立分支显式有界收敛闭环（最多 2 轮，绝不自动合并主分支）
kapi converge --fixer-cmd "./scripts/fix_from_packet.sh" --max-rounds 2 --review codex --panel auto

# 把 Gate 刚抓到的真实缺陷沉淀为 0-Token 永久机械防线
kapi checks draft --write
```

---

## v2.5 收敛、策略统一与全面超越审稿版核心升级

基于跨版本真实目标库实证与 Luna 实战复盘，**Kapi v2.5.0** 彻底消除同步/并发调度器策略分裂、攻克大体量终审打地鼠，并把对抗审稿与覆盖守卫原生编译进 `kapi gate` 与 `readonly_review`：

- **全面超越级审稿与 Oracle 覆盖守卫（`kapi gate --review codex --deep`）**：
  - **新增测试覆盖守卫与自动补跑**：按语言/测试框架独立识别被窄化 `.kapi/verify.toml` 漏跑的可收集新增/修改测试文件（尊重 `cwd`，自动排除 `conftest.py`/辅助模块防 `exit 5`），在洁净检出树自动补跑遗漏的 pytest 测试（`--no-auto-changed-tests` 可显式关闭）。
  - **原生同伙清扫 + Fail-Open 审计契约**：`readonly_review` 强制要求抓到任何安全/权限/吊销/fail-closed 缺陷时在同一轮横扫同文件及相邻模块同伙，并逐一检查 `if store is not None` / fallback 分支。
  - **高风险面自适应推理深度（`--review-effort auto|medium|high`）**：命中安全、鉴权、吊销、存储、迁移等高风险文件时，自动把 Codex 推理深度从 `medium` 升档为 `high`。
  - **并行双视角只读深审（`--deep`）**：在同一份 OS-readonly 检出上以隔离 schema/scratch 并行跑「规格逻辑与并发」+「对抗安全/Fail-Open/同伙清扫」双视角并按 `finding_id` fail-closed 合并去重。
- **整改感知累计终审与渐进检查点（`--verifier-review progressive`）**：持久化结构化 finding 指纹与规范化路径，整改轮主聚焦 `prev_rejected..HEAD` 与历史阻断文件（未触及文件的 `high` 噪音降为 advisory 终结打地鼠，同时任何真实 `critical` 仍 100% 阻断）；`progressive` 模式下对高风险面/大 diff 自动插最多 2 次增量检查点并在验证落盘事务内原子记账（**零改动 `DDL_31`**）。
- **同步/并发鉴权与租约策略统一（`provider_outcome.py`、`attempt_disposition.py`、`lease_policy.py`）**：精准识别 Claude OAuth `authentication_failed` / `login_expired` 结构化信封并执行递归去重前反伪造校验（`$0.00`、0 重试、并发风暴精确去重为 1 条 `switch_worker` 审批，覆盖 `daemon.py` 与 `scheduler.py`）；统一本地 CLI `1800s` 租约（首段 `1200s`）与头尾内容指纹进度续约；堵死 Host-Native 心跳无进展走 `reclaim` 无限续命漏洞（`require_expired=True`、`7200s` 上限、单调 `rowid`）；记录 `goal.provenance` 与 `scheduler.funnel` 执行溯源事件。

## v2.4 闭环与 Layer-5 参谋版核心升级

基于 14 个真实生产 SQLite 目标库的实证复盘，**Kapi v2.4.0** 彻底闭合 `host_native` 终验修复链路、补齐 Monorepo / Codegen 验收短板，并上线面向 `orca bot` 的不劫持 Layer-5 参谋平面：

- **全量累计终审 Diff 基线**：最终阶段的跨厂商只读复审与无工具自审现按目标初始 `contract.base_sha` 对齐全部已晋升提交，彻底修复多提交目标终审时 `base_commit == candidate_commit` 零 diff 漏审盲区。
- **完整 `host_native` 终验与修复闭环（`kapi task finalize`）**：`kapi task next` 在必选任务完成后立即标出 `ready_for_final`（优先于可选任务）；`kapi task finalize --goal-id <id>`（或 `kapi task submit --auto-finalize`）在 `final_only` 守卫下只跑终验与异源复审、绝不误派编码任务；终审驳回耗尽后原子转入 `needs_human(final_review_remediation_required)`，并在 `active` / `needs_human` / `paused` 状态下无缝允许追加修复任务直至 `verified`。
- **Monorepo `[deps]` 子包工作区 + 确定性 `[[prepare]]` 代码生成**：`.kapi/verify.toml` 新增 `workspaces = ["server", "web"]`（`--auto-deps` 自动探测）与无 Shell `[[prepare]]` 预处理步骤（如 `prisma generate`），运行结束在 `finally:` 自动清理新生成未跟踪产物避免误报防篡改，失败精确归类为 `infra_blocked:infra_prereq_missing`。
- **不劫持主流程的 Layer-5 参谋平面与 Orca 协议加固（`kapi goal advise` · `--brief` · `kapi mcp --readonly` / `--advisor` · `kapi goal orca bot-setup` · `kapi goal orca deny`）**：严格三层 MCP 拆权（`--readonly` 100% 零 SQLite 写入；`--advisor` 钉死来源身份、锁定 `--db`、事务原子限流并严禁 `kapi_task_submit`），分阶段人机确认 `orca bot` 接入（内嵌 `orca bot reply` 零噪声指引）、审批门禁 5 态投递自愈（`answered_not_delivered`）、诚实 `worker-abandon` 隔离证据与 `kapi goal orca deny` 保活软纠偏。

---

## v2.3 极速版（The Velocity Release）核心升级

真实生产仓库的秒表统计表明，把 `< 30 min` 日常需求塞进重型多 worktree 流水线会带来 3–4 倍耗时税。**Kapi v2.3.0 在绝不削弱任何零信任底线的前提下，彻底砍掉多余等待**：

- **一键零信任快车道（`kapi gate`）**：日常开发留在单热会话 100% 满速推进，提交后一步 `kapi gate --auto-deps --review codex --author-vendor <vendor>` 跑完干净检出独立 Oracle + 防篡改（`.kapi/verify.toml` / `.kapi/v3-router.toml` / `src/kapi/` / AST 删弱测试拦截）+ 可选 OS-readonly 异源复审，零残留 worktree。
- **Stage / Final 两级分层 Oracle（`tier = "stage" | "final" | "both"`）**：在 `.kapi/verify.toml` 中将秒级单测/类型检查标为 `stage`，重型 E2E/全量构建标为 `final`。中间提交跳过重型检查（`run_preflight` 同步按 scope 过滤），最终晋升强制 100% 全量过检；`stage_required_recipe_ids` 与 `required_recipe_ids` 双双锁进 `oracle_digest`。
- **按章节热会话批处理（`kapi goal from-spec --batch-by-section`）**：将同一章节紧耦合步骤合并为 1 个热会话大任务，消除 5× 冷启动上下文失忆；严格隔离窄 `write_scopes` 与通配符/无界任务，并通过精确收缩桶祖先集保证任意交错 DAG 100% 无环。
- **`--auto-deps` CoW 依赖缓存与生命周期加固（`v2.2`–`v2.3`）**：对单一无歧义 JS/TS 锁文件启用 `--ignore-scripts` + Node/Bun ABI 键控的隔离 CoW 缓存；内置 OpenSpec 兼容性更新检查（`kapi openspec status|update`）、安全垃圾回收（`kapi gc [--apply]`）与多 IDE Tier-1 路由同步（`kapi doctor --wire --apply`）。

---

## v2.0 架构大变革：核心瘦身与 Meta-Harness 升级

Kapi v2.0 基于「Kapi × T3Code × MiniMax Code」三仓源码深度审计与两轮 Buro × Codex 独立交叉评审完成全面重构：

### 1. 永久瘦身 41.1%（并由棘轮锁死防反弹）
- 永久删除 **20** 个实验性 A/B/C 自进化与 `series` 模块（`-26.3k` LOC）、**14** 个历史单终端模块（`kapi-run`、`kapi-coder` 与旧流水线）以及 `router.py` 中 5.6k 行 CLI 计费巨石（`9,852 -> 1,629` LOC）。
- 核心 `src/kapi/` 从 **`101,731` LOC（103 文件）→ `59,949` LOC（77 文件）**（净减 `-41,782` LOC），架构边界由永久不变量 **`R-KAPI-4`** 锁死（0 退役模块、0 `NativeWorker` 越权触碰 `merge_queue_v3` 或伪造 `OracleReceipt`）。
- 拆出纯单轮无工具 `ToolFreeInference`（`src/kapi/v3/tool_free.py`）专供只读复审/规划；`DDL_31` SHA-256 逐字节零改动；**0 新增外部 Python 依赖**。

### 2. 六大一等原生编程客户端接入（`src/kapi/v3/providers/`）

| 客户端 | 配置名 | v2.0 深度接入的原生能力 |
| --- | --- | --- |
| **Antigravity（AGY）** | `agy` | `--output-format stream-json`、`--effort`、`--json-schema`、`--resume`、ACP stdio JSON-RPC 传输层与 Host-Native `kapi task` 并发驱动 |
| **Codex** | `codex` | `--json`、`--output-schema`、`--subagents`、Codex App-Server JSON-RPC 传输层，以及每次 `resume`/`fork` 强制重传 `-c model_reasoning_effort=...` |
| **Claude Code** | `claude`（`cc`） | `-p`、`--output-format stream-json`、`--effort`、`--json-schema`、`--resume`、`--fork-session` 与 Host-Native `kapi task` 驱动 |
| **Orca** | `orca` | 一等 `--runtime orca`，接通原生 `effort`、`agent_models`、`agent_context`、`worktree_set_comment`、`reference_add` 与断线 `attach` |
| **T3Code** | `t3code` | 托管线程续跑、结构化事件解码与外部会话对账 |
| **MiniMax Code** | `mcode` | 内置 `mcode` CLI 配置（与 HTTP `minimax` 并存），支持 `--resume`、`--effort` 与 JSONL 流解码 |

*（`kapi router list` 同时内置 `opencode`、`qwen-code`、`kimi-code`、`qoder`、`aider`、`dsh`、`zcode`，无工具复审 API `deepseek`/`qwen`/`kimi`/`glm`/`minimax`/`mimo`/`gpt` 及本地 `ollama`。）*

### 3. 七大三仓交叉验证 Meta-Harness 模式
1. **被动版本化能力探测（`kapi router probe`）**：无侵入探活并带 TTL 缓存 CLI/协议能力快照，拒绝盲猜参数。
2. **Warm Retry 9 字段严格门禁 + 冷启动对照组**：仅当 9 项血缘/版本/工作树/模型/权限字段全量吻合时才复用原生会话（`--resume` / `exec resume`），并在懒建 `provider_sessions` 中保留确定性 A/B 冷启动对照。
3. **原生 Schema/Effort + 纯 stdlib JSON-RPC 传输层**：原始字节缓冲 `os.read` + `select.select` 严守超时的 `AcpStdioClient` 与 `CodexAppServerClient`（零三方依赖）。
4. **结构化账号配额自动恢复**：严格区分账号级 `usage_limit`（带合法未来 `resetAt`）与裸 HTTP `429`，单事务原子停泊 Goal 且不白烧重试额度。
5. **可打断 `TurnLifecycle` + 优先级 Outbox 通道**：支持执行中干净中断与分级人类提醒（`immediate` / `digest` / `silent`）。
6. **Attempt 级隐藏 Git Checkpoint**：用临时索引（`ls-files` + `update-index`，禁 `git add -A`）将验收前快照存入 `refs/kapi/checkpoints/<goal>/<attempt>`。
7. **`RunawayGuard` 早停护栏**：识别无进展重复动作循环，提前止损。

### 4. MiniMax T1 控制面与 `kapi bench`
- **单任务局部阻断**：单个任务需人工澄清（`block_task_locally`）绝不冻死 DAG 兄弟分支，任务级审批过滤贯穿就绪列表、预留、运行、续租、本地重申与外部提交全链路。
- **Working-State 约束账本（`kapi goal constrain add|close|list`）**：`<= 500` Token 紧凑规则尾注入至不可变前缀之后（零 KV Prefix Cache 失效），具备原子 CAS revision 保护。
- **`kapi hub` Shared DAG Workbench**：在统一决策中心内直接 CAS 编辑任务与约束（`/api/v1/workbench/<gid>`）。
- **单快照增量进展摘要（`kapi goal digest --since <cursor>`）**：CLI 与 `kapi mcp` 同步返回 `prefix_hash`、游标增量、`refs` 与 `has_more`。
- **双速诊断基准（`kapi bench run`）**：亚秒级运行 7 项核心不变量与 CLI 冷启动延迟检查，输出单行纯 JSON（CLI 启动约 ~65ms）。

---

## 60 秒零密钥体验

不需要 API Key，零模型费用。直接运行本地演示，亲眼看 Kapi 在隔离 Git 工作树中拦下两次真实作弊（篡改 `judge.py`、删除失败测试），并在诚实修复后结算账本：

```bash
git clone https://github.com/cmzz/kapi.git && cd kapi
uv run python examples/quickstart/run_demo.py
```

<div align="center">
<img src="docs/assets/quickstart-verify-demo.gif" alt="零凭据防作弊验证终端演示" width="860">
</div>

加上 `--keep` 可保留 SQLite 数据库，运行 `kapi goal --db <path> dashboard` 打开本地 **Mission Control** 面板。

### 快捷安装（Agent 一句话安装 / 脚本 / `uv`）

**方式 A — 直接交给你的 Agent 安装**（复制粘贴给 Claude Code、Codex、Antigravity、Kimi Code 或 Orca）：

```text
请从 https://github.com/cmzz/kapi 安装 Kapi v2.3（运行 scripts/install.sh 或按 INSTALL.md 步骤），为当前宿主注册插件，并运行 `kapi doctor --wire --apply`、`kapi router probe` 与 `kapi bench run` 确认环境就绪。
```

**方式 B — 一行全自动安装脚本**：

```bash
curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
```

**方式 C — 仅安装 CLI**（需要 Python 3.11+、Git 与 [uv](https://docs.astral.sh/uv/)）：

```bash
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version       # kapi 2.3.0
kapi doctor --wire --apply
kapi router probe
kapi bench run
```

### 在宿主中接入

| 宿主 | 安装命令 | 入口 |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`、`/kapi-spec`、`/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`、`$kapi:kapi-spec`、`$kapi:kapi-analyze` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` 技能 + Host-Native `kapi task` 原生并发子 Agent |
| **Kimi Code** | `/plugins` -> 选择 `plugins/kapi` | `kapi-goal`、`kapi-spec`、`kapi-analyze` |
| **Orca** | `kapi goal from-spec --change <id> --yes`（自动激活 `orca` + `observe`） | 多 Harness 工作台与 `kapi goal attach --host orca` |
| **手机 / Mac Mini** | `kapi serve --bind <Tailscale_IP> --port 8765 --init-token` | 认证移动控制面 + `kapi service install` 常驻守护 |

<details>
<summary><b>零摩擦 <code>from-spec</code>、约束账本与多仓 <code>workspace</code> 常用命令</b></summary>

```bash
# 快车道（< 30 min 日常需求）：热会话满速写完提交，一步零信任门禁收口
kapi gate --auto-deps --review codex --author-vendor google

# 重型 Goal（过夜/多路并行）：按章节批处理 + CoW 依赖缓存
kapi goal from-spec --change add-export --batch-by-section --auto-deps
kapi goal from-spec --change add-export --batch-by-section --auto-deps --yes

# 安全垃圾回收（默认 dry-run 预览，加 --apply 回收过期 worktree 与临时产物）
kapi gc
kapi gc --apply

# 运行中动态追加全局边界约束（<= 500 Token 尾注入，不破坏 KV Prefix Cache）
kapi goal constrain add --goal-id "$GOAL_ID" --body "严格遵循 RFC 4180 转义，不得改动 v1 schema"

# 多仓虚拟项目（非 Git 父目录包含多个仓库）
kapi workspace init
kapi workspace goal --change add-export --yes
kapi workspace verify --ws-goal-id "$WS_GOAL_ID"

# 增量进展摘要
kapi goal digest --goal-id "$GOAL_ID" --since 0 --format markdown
```

</details>

---

## 双模式执行：宿主原生并发 UI × 24×7 联邦控制面

两种模式均保持 **0 外部运行时依赖**（纯 Python stdlib + SQLite WAL），共用同一套零信任裁判：

### 模式 1 · 宿主原生并发子 Agent 驱动（`kapi task`）
```bash
kapi task next --goal-id "$GOAL_ID"
kapi task checkout --goal-id "$GOAL_ID" --host agy
# -> 用宿主原生并发工具（AGY invoke_subagent/Swarm、Claude Code Agent、Codex subagents）跑返回的 prompt
kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"
```

### 模式 2 · 联邦人工决策中心、24×7 常驻与超薄 MCP
- **联邦人工决策中心（`kapi hub` / `kapi inbox`）**：聚合显式注册的本地库（`~/.kapi/hub.toml`）与远端节点（`~/.kapi/nodes.toml`），统一呈现 `NEEDS YOU` / `DELIVERED` / `RUNNING`，坚持**联邦只读、写回真源（Owner-Routed CAS）**（远端离线 Fail-Closed，零脑裂），并内置 **Shared DAG Workbench**。
- **真异步并发调度（`kapi daemon run`）**：有界异步线程池（`--max-goal-workers 4`）、最小负载公平轮转、`Condition` 即时唤醒、单任务局部阻断；默认 `--budget-policy observe` 只记账不阻断订阅干活（按需可开 `soft`/`hard` 封顶）。
- **超薄 Stdio MCP（`kapi mcp`）**：纯 stdlib JSON-RPC 2.0，仅暴露 **5 个** 低税只读/提议工具（`kapi_inbox_list`、`kapi_decision_inspect`、`kapi_goal_status`、`kapi_task_next`、`kapi_task_submit`），返回截断 `<= 12k` 字符且**绝不提供静默审批**。
- **常驻移动控制面（`kapi serve` / `kapi service` / `kapi notify`）**：零 CDN 移动端 UI、恒定时间 Bearer 鉴权 + `X-Kapi-Action: 1` CSRF 防护、事务 Outbox（`ntfy`/飞书/HMAC Webhook）与无明文密钥 `launchd`/`systemd` 安装。

```bash
kapi hub --bind 127.0.0.1 --port 8765 --init-token --all-nodes
kapi inbox --all-nodes
kapi mcp
kapi serve --bind <Tailscale_IP> --port 8765 --init-token
kapi service install --label main --bind <Tailscale_IP> --port 8765
```

---

## 完整原生支持 Orca 与多仓工作区

在 **Orca** 中，Kapi 作为一等宿主与异步多 Harness 运行时（`--host orca --runtime orca`）原生运行：Kapi 掌管 SQLite 状态真源、DAG、账本与独立裁判；Orca 负责多 Agent 可视化舞台与进程托管。

<div align="center">
<img src="docs/assets/orca-parallel-merge-queue.gif" alt="Orca 异构多 Harness 并行与 v3 串行 Merge Queue" width="920">
</div>

- **按任务异构路由**：同一目标内可为不同子任务指派 `claude`、`codex`、`agy`、`mcode` 或 `opencode`，强制执行跨厂商隔离（`Transport ⊥ Vendor`）。
- **单仓/多仓安全并行**：不相交写范围（或乐观通配符 Worktree）并行执行，合入段统一走 **v3 串行 Merge Queue**（隔离 rebase → 受保护路径复核 → 干净检出 Oracle 复验 → `ff-only CAS` 晋升）。
- **深度榨干 Orca 原生能力**：直传 `effort`、`agent_models`、`agent_context`、`worktree_set_comment`、`reference_add`；支持断线 `kapi goal attach --host orca` 及跨节点 `orca_paired` 远端执行（`kapi node`）。

---

## 自动探测 6 类环境与适配路线

运行 `kapi goal env` 以只读方式探测宿主信号（不落盘、不回显密钥），自动匹配最佳路线：

| 优先级 | 可探测环境 | 只读探测信号 | v2.0 已落地适配 |
| --- | --- | --- | --- |
| **1** | **Orca 编排终端**（可叠加识别内层 `inner_host`） | `ORCA_TERMINAL_HANDLE` + 本机 `orca` CLI | `--runtime orca`，`from-spec` 自动激活（`observe` + 2 并发），异构路由、串行 Merge Queue 与断线 `attach` |
| **2** | **Antigravity（AGY）** | `ANTIGRAVITY_*` / `AGY_*` | Host-Native 子 Agent/Swarm 驱动（`kapi task`）+ `AntigravityWorker`（`stream-json`/`--effort`/`--json-schema`/`--resume`/ACP） |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | Host-Native 子 Agent 驱动（`kapi task`）+ `ClaudeWorker`（`stream-json`/`--effort`/`--json-schema`/`--resume`/`--fork-session`） |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | Host-Native 子 Agent 驱动（`kapi task`）+ `CodexWorker`（App-Server JSON-RPC + resume/fork 强传 `model_reasoning_effort`） |
| **5** | **Kimi CLI / MiniMax Code** | `KIMI_CLI` / `mcode` CLI | `--runtime local` + `MiniMaxCodeWorker`（`mcode` 配置，支持 `--resume` 与 `--effort`） |
| **6** | **普通终端 / Mac Mini / CI** | 无上述宿主信号 | `--runtime local`（`observe`/`soft`/`hard`）、Mac Mini 24×7 `kapi serve` + `kapi service`（`launchd`/`systemd`）与 `kapi node` |

---

## 六阶段外层交付闭环

每一个持久目标都只走 **6 个清晰、可审计的确定性阶段**（热路径零玄学自进化干扰）：

1. **Commit（承诺）**：预览并用摘要锁定基线提交、OpenSpec 场景、写范围、SHA 锁定的 Oracle 与跨厂商执行端。
2. **Plan（规划）**：编译 DAG 任务（支持按任务指定 Harness 与 `depends_on: none` / `--no-section-barriers` 跨节并行波次）并原子启动。
3. **Dispatch（派发）**：分配隔离 Git 工作树与仓库外 **`$KAPI_SCRATCH_DIR`**，过 9 字段 Warm Retry 门禁、尾注入 `<= 500` Token 约束账本，由宿主原生子 Agent（`kapi task`）或原生客户端 Worker 执行；0-Token 鉴权秒挂立即熔断，账号配额限制自动停泊等待 `resetAt`。
4. **Settle（清理、封印与记账）**：创建 attempt 级隐藏 Git Checkpoint，验收前 Fail-Closed 彻底销毁 `$KAPI_SCRATCH_DIR`，封印改动为候选提交并记账实际消耗（`observe` 只记账不阻断）。
5. **Verify（独立验收）**：在干净检出上运行独立 Oracle 与可选跨厂商只读复审（所有入口完整透出带 `file:line` 的 `blocking_findings`）。篡改受保护路径、未经声明删弱测试（合法重构走 `Kapi-Test-Refactor: <原因>` 语义裁决）或越界写入一律拒收；需澄清的任务仅局部阻断，绝不拖死兄弟分支。
6. **Deliver（签收交付）**：仅携带匹配验收回执的提交才经串行 rebase + `ff-only CAS` 晋升。Kapi 绝不背着你 push 或合并。

---

## 确定性检查棘轮与校准基准

与其把文字教训堆进 Prompt 赌模型记得住，Kapi 全面转向 **0-Token 机械检查** 与 **可复现离线校准基准**：

- **项目检查棘轮（`kapi checks`）**：
  - `kapi checks init`：脚手架化 `.kapi/checks/manifest.toml` 与 `sgconfig.yml`。
  - `kapi checks draft`：从已证实的 `kapi gate` 阻塞缺陷直接起草 Red-Before-Green 检查草稿。
  - `kapi checks harden`：运行 Diff 级变异测试，将存活变异体直接转为 `regression-test` 棘轮加固草稿。
  - `kapi checks prove`：在隔离 detached worktree 执行 **Red-Before-Green** 正向证伪并签发 SHA-256 `prove-receipt.json`。
  - `kapi checks promote`：核验凭据与跨厂商复审后，经 WAL 事务原子晋升进 `.kapi/verify.toml`（失败自动回滚，并自动保留主测试基线）。
  - `kapi checks run` / `retire` / `audit`：0-Token 批量拦截回归。
- **36 例验证与裁决离线校准基准（`kapi bench verify`）**：零 API 消耗一键回归 36 例标注样本（干净提交、假绿测试、测试篡改、裁决器 v2 防虚高、脱敏密钥拦截、SARIF/JSON 扫描器、工具 × 模型正交、E3 探针、Diff 变异与真实门禁 p50/p95 延迟）。
- **Meta-Harness 诊断切片（`kapi bench run`）**：一键验证 7 项 v2.0 核心不变量与 CLI 冷启动延迟，输出单行纯 JSON。
- **受控协作探针（`kapi collaboration`）**：只读三臂对照协议（`solo` / `relay` / `swarm`）。

<div align="center">
<img src="docs/assets/mission-control-dashboard.png" alt="Kapi Mission Control 与联邦人工决策中心" width="900">
</div>

---

## 能力状态一览

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| **证据完整性、工具 × 模型正交、E3 探针、Diff 变异与校准基准** | 稳定（`v3.4`–`v3.6`） | `agy-claude` 与 `--review-model`、Ratchet 基线保留、类型化测试收据、裁决器 v2、默认脱敏 Diff 密钥门禁 + SARIF/JSON 扫描器桥、受控 E3 探针、`--mutate` / `kapi checks harden`、语义影响图、36 例 `kapi bench verify` |
| **分支全生命周期（`kapi pulse` / `start` / `land`）与 SQL/ORM 审稿包** | 稳定（`v3.2`–`v3.3`） | 0-Token 跨 worktree `kapi pulse`、拉新基线 `kapi start`、安全收口 `kapi land`、0-Token DDL/读写兄弟雷达、Diff 触发 SQL/ORM 包、`base_sha` 冻结 `.kapi/review-focus.md` |
| **零信任验证与收敛内核（`kapi gate` / `converge`）** | 稳定（`v3.0`–`v3.1`） | Oracle 与跨厂商/异构面板双路并行、`E0–E4` 裁决、`--preflight`、`--review-only`、`--format markdown`、内置 `--fixer`、有状态 `gate_sessions.db`、瞬态自愈 |
| **极速快车道、两级 Oracle 与生命周期加固（`kapi gc` / `openspec`）** | 稳定（`v2.2`–`v2.5`） | `.kapi/verify.toml` `tier = "stage" \| "final"`、`--batch-by-section`、`--auto-deps` CoW 缓存、`kapi openspec status\|update`、安全 `kapi gc` |
| **Meta-Harness 核心与 7 大原生客户端** | 稳定（`v2.0`–`v3.6`） | `antigravity`、`codex`、`claude`、`cursor`、`orca`、`t3code`、`mcode` + 廉价执行牛马（`mimo`、`deepseek`、`qwen`、`ollama`）；零信任架构边界由 `R-KAPI-4` 与 `R-KAPI-5` 永久锁死 |
| **MiniMax T1 控制面与 `kapi bench`** | 稳定（`v2.0.0`） | 单任务局部阻断、`<= 500` Token `kapi goal constrain`、`kapi hub` Shared DAG Workbench、单快照增量 `kapi goal digest --since`、`kapi bench run` |
| **宿主原生并发子 Agent 驱动（`kapi task`）** | 稳定 | AGY / Codex / Claude Code / Orca 原生并发子 Agent 卡片 + 无损续租与 WIP `.patch` 归档 |
| **联邦决策中心与超薄 MCP（`kapi hub` / `inbox` / `mcp`）** | 稳定 | 聚合本地与远端节点、Owner-Routed CAS 写回、5 工具纯 stdlib MCP 且零静默审批 |
| **跨节点远端与 24×7 常驻（`kapi node` / `serve` / `service`）** | 稳定 | 0 外部依赖；Mac Mini `launchd`/`systemd`、`orca_paired`/`ssh`/`http` 远端派发、移动控制面与 `ntfy`/飞书/HMAC Outbox |
| **多仓虚拟工作区（`kapi workspace`）** | 稳定 | 非 Git 目录协同多仓 Goal 与跨仓只读契约联验 |
| **双侧评审与检查棘轮（`kapi spec` / `checks`）** | 稳定 | 盲评 `/kapi-spec`、`from-spec`（`.kapi/verify.toml` + `observe` 默认预算）、0-Token Red-Before-Green 机械检查 |
| **只读协作探针（`kapi collaboration`）** | 协议探针 | 支持本机 `local-probe` 与 Codex/AGY 事件审计 |

---

## 文档导航

| 主题 | 链接 |
| --- | --- |
| 60 秒零密钥演示 | [examples/quickstart/README.md](examples/quickstart/README.md) |
| 系统架构与设计原则 | [docs/architecture.md](docs/architecture.md) · [docs/principles.md](docs/principles.md) |
| 安装、升级与回退 | [INSTALL.md](INSTALL.md) · [INSTALL.zh-CN.md](INSTALL.zh-CN.md) |
| 三层配置与 CLI 契约（`v2.0`） | [docs/usage.md](docs/usage.md) · [docs/cli.md](docs/cli.md) |
| 宿主插件与持久目标手册 | [plugins/kapi/README.md](plugins/kapi/README.md) · [kapi-goal](plugins/kapi/commands/kapi-goal.md) |
| Orca 多 Harness 运行时规格 | [openspec/changes/orca-runtime/proposal.md](openspec/changes/orca-runtime/proposal.md) |
| 协作对照探针（`solo/relay/swarm`） | [docs/collaboration.md](docs/collaboration.md) |
| 发布说明与路线图 | [GitHub Releases (v3.6.1)](https://github.com/cmzz/kapi/releases/tag/v3.6.1) · [docs/roadmap.md](docs/roadmap.md) |

## 开发与贡献

```bash
uv sync --locked
uv run pytest -q
uv run kapi checks run
uv run kapi bench verify
uv run kapi bench run
bash scripts/check-doc-refs.sh
```

行为变更走 OpenSpec（`openspec/changes/`）并附带隔离测试（`tmp_path` + 假子进程）。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 致谢与许可证

Kapi 起源于 [winewei/agent-spine](https://github.com/winewei/agent-spine)，此后独立演进。[MIT](LICENSE).
